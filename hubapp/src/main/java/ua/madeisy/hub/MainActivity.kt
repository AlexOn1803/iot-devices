package ua.madeisy.hub

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.Network
import android.os.Build
import android.os.Bundle
import android.view.WindowManager
import android.webkit.CookieManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Job
import kotlinx.coroutines.MainScope
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

/**
 * Весь інтерфейс — сама панель хаба: вдома відкривається напряму з Raspberry Pi,
 * поза домом — через ретранслятор. Тому все нове в хабі одразу є і в додатку.
 */
class MainActivity : Activity() {
    val scope = MainScope()
    private lateinit var web: WebView
    private lateinit var bridge: Bridge

    /** Звідки зараз відкрита панель: http://<pi>:8380, https://…workers.dev або "" (сторінка підключення). */
    private var origin = ""
    var lastError: String? = null
        private set
    val via get() = when {
        origin.isBlank() -> ""
        origin == hub.link.conf.value.lanOrigin -> "lan"
        else -> "relay"
    }

    private var openJob: Job? = null
    private var netJob: Job? = null
    private var micPerm: CompletableDeferred<Boolean>? = null

    private val netCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) = onNetworkChanged()
        override fun onLost(network: Network) = onNetworkChanged()
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG)
        web = WebView(this)
        setContentView(web)
        web.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            mediaPlaybackRequiresUserGesture = false
            setSupportZoom(false)
            allowFileAccess = false
        }
        // alert / confirm / prompt панелі — стандартні діалоги
        web.webChromeClient = WebChromeClient()
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, req: WebResourceRequest): Boolean {
                val u = req.url.toString()
                if (u.startsWith("file:///android_asset/") || (origin.isNotBlank() && u.startsWith(origin))) return false
                // зовнішні посилання — у браузері, а не всередині додатка (туди не потрапляє window.HubApp)
                runCatching { startActivity(Intent(Intent.ACTION_VIEW, req.url)) }
                return true
            }

            override fun onReceivedError(view: WebView, req: WebResourceRequest, err: WebResourceError) {
                if (req.isForMainFrame && origin.isNotBlank()) showOffline(err.description?.toString())
            }
        }
        bridge = Bridge(this)
        web.addJavascriptInterface(bridge, "HubApp")

        (getSystemService(CONNECTIVITY_SERVICE) as ConnectivityManager).registerDefaultNetworkCallback(netCallback)
        openHub()
        HubService.sync(this)
    }

    override fun onResume() {
        super.onResume()
        // повернулись додому / пішли з дому, поки додаток був у фоні — відкрити панель найкоротшим шляхом
        if (origin.isBlank() && hub.link.conf.value.configured) openHub() else recheckRoute()
    }

    override fun onDestroy() {
        runCatching { (getSystemService(CONNECTIVITY_SERVICE) as ConnectivityManager).unregisterNetworkCallback(netCallback) }
        bridge.close()
        web.destroy()
        scope.cancel()
        super.onDestroy()
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() = goBack()

    private fun goBack() {
        web.evaluateJavascript("window.hubAppBack ? hubAppBack() : false") { r ->
            if (r != "true") finish()
        }
    }

    // ---- який шлях до хаба

    /** Відкрити панель хаба (або сторінку підключення, якщо хаб ще не підключено). */
    fun openHub() {
        openJob?.cancel()
        openJob = scope.launch {
            val c = hub.link.conf.value
            if (!c.configured) {
                origin = ""
                lastError = null
                web.loadUrl("file:///android_asset/setup.html")
                return@launch
            }
            val o = pickOrigin(c)
            setCookie(o, c.session)
            origin = o
            lastError = null
            web.loadUrl("$o/")
        }
    }

    private suspend fun pickOrigin(c: HubConf): String = when {
        c.lanOrigin.isNotBlank() && hub.link.reachable(c.lanOrigin) -> c.lanOrigin
        c.relayOrigin.isNotBlank() -> c.relayOrigin
        else -> c.lanOrigin
    }

    private fun recheckRoute() {
        val c = hub.link.conf.value
        if (!c.configured || origin.isBlank()) return
        scope.launch {
            val best = pickOrigin(c)
            if (best != origin) openHub()
        }
    }

    private fun onNetworkChanged() {
        hub.link.reconnectNow()
        netJob?.cancel()
        netJob = scope.launch {
            delay(2500)     // мережа ще встановлюється
            if (origin.isBlank() && hub.link.conf.value.configured) openHub() else recheckRoute()
        }
    }

    private fun setCookie(o: String, session: String) {
        val cm = CookieManager.getInstance()
        cm.setAcceptCookie(true)
        val secure = if (o.startsWith("https://")) "; Secure" else ""
        cm.setCookie(o, "hub=$session; Path=/; Max-Age=31536000$secure")
        cm.flush()
    }

    private fun showOffline(err: String?) {
        lastError = err
        origin = ""
        web.loadUrl("file:///android_asset/setup.html#offline")
    }

    // ---- для Bridge

    fun js(code: String) = runOnUiThread { web.evaluateJavascript(code, null) }

    fun keepScreenOn(on: Boolean) = runOnUiThread {
        if (on) window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        else window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    }

    suspend fun ensureMic(): Boolean {
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) return true
        val d = CompletableDeferred<Boolean>()
        micPerm = d
        requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQ_MIC)
        return d.await()
    }

    fun askNotificationPermission() {
        if (Build.VERSION.SDK_INT >= 33 && AppPrefs.notify(this) &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQ_NOTIFY)
    }

    override fun onRequestPermissionsResult(code: Int, perms: Array<out String>, results: IntArray) {
        super.onRequestPermissionsResult(code, perms, results)
        if (code == REQ_MIC) {
            micPerm?.complete(results.firstOrNull() == PackageManager.PERMISSION_GRANTED)
            micPerm = null
        }
        if (code == REQ_NOTIFY) HubService.sync(this)
    }

    companion object {
        private const val REQ_MIC = 1
        private const val REQ_NOTIFY = 2
    }
}
