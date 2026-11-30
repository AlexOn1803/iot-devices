package ua.madeisy.hub

import android.util.Base64
import android.webkit.JavascriptInterface
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import ua.madeisy.hub.flash.Flasher
import java.io.IOException

/**
 * window.HubApp у панелі хаба (і на сторінці підключення). Виклики асинхронні:
 * панель передає id, відповідь приходить у window.hubAppReply(id, ok, data).
 * Сторінки з інших сайтів сюди не потрапляють: MainActivity відкриває лише хаб і власні сторінки.
 */
class Bridge(private val act: MainActivity) {
    private val mic = Mic()
    private val flasher = Flasher(act.applicationContext)
    private val link get() = act.hub.link

    @JavascriptInterface
    fun call(id: String, method: String, args: String) {
        val a = runCatching { JSONObject(args) }.getOrDefault(JSONObject())
        act.scope.launch {
            try {
                reply(id, true, handle(method, a))
            } catch (e: Exception) {
                reply(id, false, JSONObject().put("error", e.message ?: e.toString()))
            }
        }
    }

    /** Образ прошивки окремо, без JSON: це кілька мегабайт base64. */
    @JavascriptInterface
    fun usbWrite(id: String, b64: String, erase: Boolean, board: String) {
        act.scope.launch {
            try {
                val img = withContext(Dispatchers.Default) { Base64.decode(b64, Base64.DEFAULT) }
                act.keepScreenOn(true)
                flasher.write(img, erase, board) { text, pct ->
                    event(JSONObject().put("t", "flash").put("text", text).put("pct", pct))
                }
                reply(id, true, JSONObject())
            } catch (e: Exception) {
                reply(id, false, JSONObject().put("error", e.message ?: e.toString()))
            } finally {
                act.keepScreenOn(false)
            }
        }
    }

    @JavascriptInterface
    fun version(): String = BuildConfig.VERSION_NAME

    private suspend fun handle(m: String, a: JSONObject): JSONObject = when (m) {
        "info" -> {
            val c = link.conf.value
            JSONObject().put("version", BuildConfig.VERSION_NAME).put("notify", AppPrefs.notify(act))
                .put("via", act.via).put("lan", c.lanOrigin).put("relay", c.relayOrigin).put("name", c.name)
                .put("error", act.lastError ?: "").put("configured", c.configured)
        }
        "setNotify" -> {
            val on = a.optBoolean("on")
            AppPrefs.setNotify(act, on)
            if (on) act.askNotificationPermission()
            HubService.sync(act)
            JSONObject()
        }
        "learn" -> {
            // панель знає адресу ретранслятора — щоб додаток міг відкрити хаб і поза домом
            val c = link.conf.value
            val relay = a.optString("relay").trim()
            val name = a.optString("name").trim()
            var n = c
            if (relay.isNotBlank() && relay != c.relay) n = n.copy(relay = relay)
            if (name.isNotBlank() && name != c.name) n = n.copy(name = name)
            if (n != c && c.configured) { n.save(act); link.setConf(n) }
            JSONObject()
        }
        "forget" -> {
            link.forget()
            HubService.sync(act)
            act.openHub()
            JSONObject()
        }
        "discover" -> JSONObject().put("hubs", JSONArray(Discovery.find(act).map { it.json() }))
        "connect" -> {
            val c = link.login(a.optString("address"), a.optString("pin")).getOrThrow()
            link.setConf(c)
            act.askNotificationPermission()
            HubService.sync(act)
            act.openHub()
            JSONObject()
        }
        "retry" -> { act.openHub(); JSONObject() }
        "mic" -> {
            if (!act.ensureMic()) throw IOException("Дозволь додатку мікрофон (Налаштування телефона → Додатки → Хаб → Дозволи)")
            val pcm = mic.record()
            JSONObject().put("pcm", withContext(Dispatchers.Default) { Base64.encodeToString(pcm, Base64.NO_WRAP) })
        }
        "micStop" -> { mic.stop(); JSONObject() }
        "usbOpen" -> flasher.open { text -> event(JSONObject().put("t", "flash").put("text", text)) }
        "usbClose" -> { withContext(Dispatchers.IO) { flasher.close() }; JSONObject() }
        else -> throw IOException("Невідома дія: $m")
    }

    private fun reply(id: String, ok: Boolean, data: JSONObject) =
        act.js("window.hubAppReply&&hubAppReply(${JSONObject.quote(id)},$ok,$data)")

    private fun event(j: JSONObject) = act.js("window.hubAppEvent&&hubAppEvent($j)")

    fun close() {
        mic.stop()
        flasher.close()
    }
}
