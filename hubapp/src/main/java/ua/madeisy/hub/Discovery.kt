package ua.madeisy.hub

import android.content.Context
import android.net.ConnectivityManager
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.net.Inet4Address
import java.util.concurrent.TimeUnit
import kotlin.coroutines.resume
import kotlinx.coroutines.suspendCancellableCoroutine

/** Знайти хаб у домашній мережі: mDNS (_iothub._tcp, його оголошує install.sh), інакше — перебір /24. */
object Discovery {
    data class Found(val host: String, val port: Int, val name: String) {
        fun json(): JSONObject = JSONObject().put("host", host).put("port", port).put("name", name)
    }

    suspend fun find(ctx: Context): List<Found> {
        val viaMdns = runCatching { mdns(ctx) }.getOrDefault(emptyList())
        if (viaMdns.isNotEmpty()) return viaMdns
        return scan(ctx)
    }

    @Suppress("DEPRECATION")
    private suspend fun mdns(ctx: Context): List<Found> = withContext(Dispatchers.IO) {
        val nsd = ctx.getSystemService(Context.NSD_SERVICE) as NsdManager
        val seen = mutableListOf<NsdServiceInfo>()
        val listener = object : NsdManager.DiscoveryListener {
            override fun onStartDiscoveryFailed(t: String?, e: Int) {}
            override fun onStopDiscoveryFailed(t: String?, e: Int) {}
            override fun onDiscoveryStarted(t: String?) {}
            override fun onDiscoveryStopped(t: String?) {}
            override fun onServiceFound(s: NsdServiceInfo) { synchronized(seen) { seen += s } }
            override fun onServiceLost(s: NsdServiceInfo) {}
        }
        nsd.discoverServices("_iothub._tcp", NsdManager.PROTOCOL_DNS_SD, listener)
        delay(3000)
        runCatching { nsd.stopServiceDiscovery(listener) }
        val out = mutableListOf<Found>()
        for (s in synchronized(seen) { seen.toList() }) {
            // старий API дозволяє лише одне розпізнавання за раз — по черзі
            val r = withTimeoutOrNull(3000) {
                suspendCancellableCoroutine<NsdServiceInfo?> { cont ->
                    nsd.resolveService(s, object : NsdManager.ResolveListener {
                        override fun onResolveFailed(i: NsdServiceInfo?, e: Int) { if (cont.isActive) cont.resume(null) }
                        override fun onServiceResolved(i: NsdServiceInfo) { if (cont.isActive) cont.resume(i) }
                    })
                }
            } ?: continue
            val host = (r.host as? Inet4Address)?.hostAddress ?: continue
            if (out.none { it.host == host }) out += Found(host, r.port, r.serviceName.removePrefix("IoT hub "))
        }
        out
    }

    /** Перебір підмережі телефона: GET http://x.x.x.N:8380/api/info. */
    private suspend fun scan(ctx: Context): List<Found> = withContext(Dispatchers.IO) {
        val cm = ctx.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        val lp = cm.getLinkProperties(cm.activeNetwork) ?: return@withContext emptyList()
        val me = lp.linkAddresses.map { it.address }.filterIsInstance<Inet4Address>().firstOrNull()
            ?: return@withContext emptyList()
        val prefix = me.hostAddress!!.substringBeforeLast(".")
        val http = OkHttpClient.Builder().connectTimeout(700, TimeUnit.MILLISECONDS)
            .readTimeout(1000, TimeUnit.MILLISECONDS).callTimeout(1500, TimeUnit.MILLISECONDS).build()
        val gate = Semaphore(48)
        coroutineScope {
            (1..254).map { n ->
                async {
                    gate.withPermit {
                        val host = "$prefix.$n"
                        runCatching {
                            http.newCall(Request.Builder().url("http://$host:8380/api/info").build()).execute().use { r ->
                                val j = JSONObject(r.body?.string() ?: "{}")
                                if (r.isSuccessful && j.optString("app") == "iot-hub") Found(host, 8380, j.optString("name")) else null
                            }
                        }.getOrNull()
                    }
                }
            }.awaitAll().filterNotNull()
        }
    }
}
