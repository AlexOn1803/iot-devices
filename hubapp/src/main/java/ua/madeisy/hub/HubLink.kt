package ua.madeisy.hub

import android.content.Context
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.io.IOException
import java.security.MessageDigest
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

/**
 * Куди підключатися. [session] — те саме, що cookie «hub» веб-панелі (sha256("web:"+токен)):
 * з ним пускають і напряму вдома (http://<pi>:8380), і через ретранслятор (https://…workers.dev).
 */
data class HubConf(
    val lan: String = "",
    val port: Int = 8380,
    val relay: String = "",
    val session: String = "",
    val name: String = "",
) {
    val configured get() = session.isNotBlank() && (lan.isNotBlank() || relay.isNotBlank())
    val lanOrigin get() = if (lan.isBlank()) "" else "http://$lan:$port"
    val relayOrigin get() = relay.trim().trimEnd('/').let { if (it.isBlank() || it.startsWith("http")) it else "https://$it" }

    companion object {
        fun load(ctx: Context): HubConf {
            val p = ctx.getSharedPreferences("hub", Context.MODE_PRIVATE)
            return HubConf(p.getString("lan", "") ?: "", p.getInt("port", 8380), p.getString("relay", "") ?: "",
                p.getString("session", "") ?: "", p.getString("name", "") ?: "")
        }

        fun sessionOf(token: String): String =
            MessageDigest.getInstance("SHA-256").digest("web:$token".toByteArray()).joinToString("") { "%02x".format(it) }
    }

    fun save(ctx: Context) {
        ctx.getSharedPreferences("hub", Context.MODE_PRIVATE).edit()
            .putString("lan", lan).putInt("port", port).putString("relay", relay)
            .putString("session", session).putString("name", name).apply()
    }
}

enum class Via { NONE, LAN, RELAY }

data class LinkStatus(val via: Via = Via.NONE, val hubOnline: Boolean = false, val error: String? = null) {
    val connected get() = via != Via.NONE && hubOnline
}

/** Пристрій хаба — як у повідомленні hello. */
data class HubDevice(val key: String, val name: String, val kind: String)

/**
 * Власне (нативне) з'єднання з хабом — для сповіщень і віджетів, коли панель закрита.
 * Тримається, поки є хоч один «користувач» ([hold]/[release]): фоновий сервіс або віджет, що чекає відповіді.
 */
class HubLink(private val ctx: Context, private val scope: CoroutineScope) {
    private val _conf = MutableStateFlow(HubConf.load(ctx))
    val conf: StateFlow<HubConf> = _conf

    private val _status = MutableStateFlow(LinkStatus())
    val status: StateFlow<LinkStatus> = _status

    private val _devices = MutableStateFlow<List<HubDevice>>(emptyList())
    val devices: StateFlow<List<HubDevice>> = _devices

    /** Стани пристроїв так, як надсилає хаб ({"online":…, "vals":…} / {"state":{"comps":…}}). */
    val states = ConcurrentHashMap<String, JSONObject>()

    /** Ключ пристрою, стан якого змінився ("*" — прийшов повний знімок). */
    private val _changes = MutableSharedFlow<String>(extraBufferCapacity = 256)
    val changes: SharedFlow<String> = _changes

    /** Сповіщення правил / термостатів / розкладів хаба: (заголовок, текст). */
    private val _notify = MutableSharedFlow<Pair<String, String>>(extraBufferCapacity = 16)
    val notifications: SharedFlow<Pair<String, String>> = _notify

    val http: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.SECONDS)
        .pingInterval(20, TimeUnit.SECONDS)
        .build()

    @Volatile private var ws: WebSocket? = null
    private val pending = ConcurrentHashMap<Int, CompletableDeferred<JSONObject>>()
    private val ids = AtomicInteger(1)
    private val holders = AtomicInteger(0)
    private var loop: Job? = null
    private val kick = Channel<Unit>(Channel.CONFLATED)

    fun setConf(c: HubConf) {
        c.save(ctx)
        _conf.value = c
        reconnectNow()
    }

    fun forget() {
        setConf(HubConf())
        states.clear()
        _devices.value = emptyList()
    }

    /** Почати тримати з'єднання (сервіс, віджет). */
    fun hold() {
        holders.incrementAndGet()
        if (loop?.isActive != true) loop = scope.launch(Dispatchers.IO) { run() }
        kick.trySend(Unit)
    }

    fun release() {
        if (holders.decrementAndGet() <= 0) {
            holders.set(0)
            ws?.close(1000, "bye")
        }
    }

    /** Мережа змінилась: удома — напряму, поза домом — через ретранслятор. */
    fun reconnectNow() {
        ws?.close(1000, "reconnect")
        kick.trySend(Unit)
    }

    private suspend fun run() {
        while (true) {
            val c = _conf.value
            if (!c.configured || holders.get() <= 0) {
                _status.value = LinkStatus()
                if (holders.get() <= 0) { loop = null; return }
                kick.receive()
                continue
            }
            var closed: CompletableDeferred<String?>? = null
            if (c.lan.isNotBlank()) closed = open("ws://${c.lan}:${c.port}/ws", Via.LAN, 2500)
            if (closed == null && c.relayOrigin.isNotBlank()) {
                val base = c.relayOrigin.replaceFirst("https://", "wss://").replaceFirst("http://", "ws://")
                closed = open("$base/ws", Via.RELAY, 9000)
            }
            if (closed == null) {
                _status.value = LinkStatus(error = "Хаб недоступний")
                withTimeoutOrNull(20_000) { kick.receive() }
                continue
            }
            val reason = closed.await()
            ws = null
            pending.values.forEach { it.completeExceptionally(IOException("З'єднання з хабом обірвалось")) }
            pending.clear()
            _status.value = LinkStatus(error = reason)
            withTimeoutOrNull(3000) { kick.receive() }
        }
    }

    private suspend fun open(url: String, via: Via, timeoutMs: Long): CompletableDeferred<String?>? {
        val opened = CompletableDeferred<Boolean>()
        val closed = CompletableDeferred<String?>()
        val listener = object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                ws = webSocket
                // напряму хаб одразу на зв'язку; через ретранслятор — чекаємо {"t":"hub","online":true}
                _status.value = LinkStatus(via = via, hubOnline = via == Via.LAN)
                opened.complete(true)
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                if (text == "pong") return
                val j = runCatching { JSONObject(text) }.getOrNull() ?: return
                handle(j, via)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                opened.complete(false); closed.complete(reason.ifBlank { null })
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                opened.complete(false)
                closed.complete(if (response?.code == 401) "Хаб не прийняв вхід — підключи його заново (PIN)" else t.message)
            }
        }
        val req = Request.Builder().url(url).header("Cookie", "hub=" + _conf.value.session).build()
        val sock = http.newWebSocket(req, listener)
        val ok = withTimeoutOrNull(timeoutMs) { opened.await() } ?: false
        if (!ok) { sock.cancel(); return null }
        return closed
    }

    private fun handle(j: JSONObject, via: Via) {
        when (j.optString("t")) {
            "hub" -> {
                val online = j.optBoolean("online")
                _status.value = _status.value.copy(hubOnline = online, error = if (online) null else "Raspberry Pi не на зв'язку")
                if (online) send(JSONObject().put("t", "get"))
            }
            "hello" -> {
                val arr = j.optJSONArray("devices")
                if (arr != null) _devices.value = (0 until arr.length()).mapNotNull { i ->
                    arr.optJSONObject(i)?.let { HubDevice(it.optString("key"), it.optString("name"), it.optString("kind")) }
                }
                // запам'ятати обидві адреси: удома — напряму, поза домом — ретранслятор
                val c = _conf.value
                var n = c
                val lan = j.optString("lan")
                if (lan.isNotBlank() && lan != c.lan) n = n.copy(lan = lan, port = j.optInt("port", c.port))
                val relay = j.optString("relay")
                if (relay.isNotBlank() && relay != c.relay) n = n.copy(relay = relay)
                val name = j.optString("title").ifBlank { j.optString("name") }
                if (name.isNotBlank() && name != c.name) n = n.copy(name = name)
                if (n != c) { n.save(ctx); _conf.value = n }
                if (via == Via.RELAY && !_status.value.hubOnline) _status.value = _status.value.copy(hubOnline = true)
                _changes.tryEmit("*")
            }
            "snapshot" -> {
                val st = j.optJSONObject("states") ?: return
                st.keys().forEach { k -> st.optJSONObject(k)?.let { states[k] = it } }
                _changes.tryEmit("*")
            }
            "state" -> {
                val k = j.optString("key")
                val st = j.optJSONObject("state") ?: return
                states[k] = st
                _changes.tryEmit(k)
            }
            "ack" -> pending.remove(j.optInt("id"))?.complete(j)
            "notify" -> _notify.tryEmit(j.optString("title") to j.optString("text"))
        }
    }

    fun send(j: JSONObject): Boolean = ws?.send(j.toString()) == true

    suspend fun awaitConnected(timeoutMs: Long): Boolean =
        withTimeoutOrNull(timeoutMs) {
            while (!_status.value.connected) kotlinx.coroutines.delay(100)
            true
        } ?: false

    /** Команда з очікуванням підтвердження хаба. */
    suspend fun request(j: JSONObject, timeoutMs: Long = 8000): Result<JSONObject> = withContext(Dispatchers.IO) {
        val id = ids.getAndIncrement()
        val d = CompletableDeferred<JSONObject>()
        pending[id] = d
        if (!send(j.put("id", id))) { pending.remove(id); return@withContext Result.failure(IOException("Немає з'єднання з хабом")) }
        val r = withTimeoutOrNull(timeoutMs) { runCatching { d.await() } }
        pending.remove(id)
        when {
            r == null -> Result.failure(IOException("Хаб не відповів"))
            r.isFailure -> Result.failure(r.exceptionOrNull()!!)
            !r.getOrThrow().optBoolean("ok") -> Result.failure(IOException(r.getOrThrow().optString("error", "Помилка хаба")))
            else -> Result.success(r.getOrThrow())
        }
    }

    /** Разова дія (віджет): підключитись, виконати, відпустити з'єднання (якщо його не тримає сервіс). */
    suspend fun <T> withLink(timeoutMs: Long = 15_000, block: suspend () -> T): Result<T> {
        hold()
        try {
            if (!awaitConnected(timeoutMs)) return Result.failure(IOException(_status.value.error ?: "Хаб недоступний"))
            return runCatching { block() }
        } finally {
            release()
        }
    }

    // ---- підключення телефона до хаба ----

    /** Чи відповідає хаб за цією адресою (коротко, щоб вибрати: напряму чи через ретранслятор). */
    suspend fun reachable(origin: String, timeoutMs: Long = 1500): Boolean = withContext(Dispatchers.IO) {
        if (origin.isBlank()) return@withContext false
        val c = http.newBuilder().connectTimeout(timeoutMs, TimeUnit.MILLISECONDS)
            .readTimeout(timeoutMs, TimeUnit.MILLISECONDS).callTimeout(timeoutMs + 500, TimeUnit.MILLISECONDS).build()
        runCatching {
            c.newCall(Request.Builder().url("$origin/api/info").build()).execute().use { r ->
                r.isSuccessful && JSONObject(r.body?.string() ?: "{}").optString("app") == "iot-hub"
            }
        }.getOrDefault(false)
    }

    /**
     * Вхід PIN-кодом (той самий, що у веб-панелі). [address] — IP Pi (192.168.0.10[:8380])
     * або адреса ретранслятора (https://iot-hub.….workers.dev). Повертає налаштування з сесією.
     */
    suspend fun login(address: String, pin: String): Result<HubConf> = withContext(Dispatchers.IO) {
        runCatching {
            val a = address.trim().trimEnd('/')
            if (a.isBlank()) throw IOException("Вкажи адресу хаба")
            val isRelay = a.startsWith("https://") || a.contains(".workers.dev")
            val origin: String
            var conf: HubConf
            if (isRelay) {
                origin = if (a.startsWith("http")) a else "https://$a"
                conf = HubConf(relay = origin)
            } else {
                val hp = a.removePrefix("http://")
                val host = hp.substringBefore(":")
                val port = hp.substringAfter(":", "8380").toIntOrNull() ?: 8380
                origin = "http://$host:$port"
                conf = HubConf(lan = host, port = port)
            }
            // удома, поки відкрите «вікно пари» (15 хв після запуску хаба), PIN не потрібен
            if (!isRelay && pin.isBlank()) {
                http.newCall(Request.Builder().url("$origin/api/pair").build()).execute().use { r ->
                    val j = JSONObject(r.body?.string() ?: "{}")
                    if (!r.isSuccessful) throw IOException(j.optString("error", "Хаб відповів ${r.code}") + ". Або введи PIN.")
                    return@runCatching conf.copy(session = HubConf.sessionOf(j.getString("token")),
                        relay = j.optString("relay"), name = j.optString("name"))
                }
            }
            val body = JSONObject().put("pin", pin.trim()).toString().toRequestBody("application/json".toMediaType())
            http.newCall(Request.Builder().url("$origin/api/login").post(body).build()).execute().use { r ->
                if (!r.isSuccessful) {
                    val j = runCatching { JSONObject(r.body?.string() ?: "{}") }.getOrDefault(JSONObject())
                    throw IOException(j.optString("error", "Хаб відповів ${r.code}"))
                }
                val sess = r.headers("Set-Cookie").firstNotNullOfOrNull { c ->
                    Regex("(?:^|;\\s*)hub=([^;]+)").find(c)?.groupValues?.get(1)
                } ?: throw IOException("Хаб не видав сесію")
                conf = conf.copy(session = sess)
            }
            conf
        }
    }
}
