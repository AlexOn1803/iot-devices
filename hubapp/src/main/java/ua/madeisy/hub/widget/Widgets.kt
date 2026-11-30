package ua.madeisy.hub.widget

import android.app.PendingIntent
import android.appwidget.AppWidgetManager
import android.appwidget.AppWidgetProvider
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.view.View
import android.widget.RemoteViews
import android.widget.Toast
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.conflate
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import ua.madeisy.hub.HubApplication
import ua.madeisy.hub.HubDevice
import ua.madeisy.hub.MainActivity
import ua.madeisy.hub.R
import ua.madeisy.hub.hub
import java.util.concurrent.ConcurrentHashMap
import kotlin.math.abs
import kotlin.math.roundToInt

/** Коротко про пристрій для віджета. */
data class Brief(val key: String, val name: String, val on: Boolean, val text: String, val online: Boolean, val toggle: Boolean) {
    fun json(): JSONObject = JSONObject().put("n", name).put("on", on).put("t", text).put("o", online).put("s", toggle)

    companion object {
        fun of(key: String, j: JSONObject) = Brief(key, j.optString("n", key), j.optBoolean("on"), j.optString("t"),
            j.optBoolean("o"), j.optBoolean("s"))
    }
}

/**
 * Віджети показують стан з хаба. Живий стан — коли працює фонове з'єднання (сповіщення);
 * інакше — останній відомий, а натискання саме коротко підключається до хаба.
 */
object Widgets {
    private const val PREF = "widgets"
    private val OUT = setOf("relay", "pwm", "ws2812", "tuya")
    private val busy = ConcurrentHashMap.newKeySet<String>()
    private val errors = ConcurrentHashMap<String, String>()

    fun watch(app: HubApplication) {
        app.scope.launch {
            app.link.changes.conflate().collect {
                saveCache(app)
                updateAll(app)
                delay(300)
            }
        }
    }

    // ---- що показувати

    fun compute(d: HubDevice, st: JSONObject?): Brief {
        val online = st?.optBoolean("online", false) ?: false
        return when (d.kind) {
            "tuya" -> {
                val v = st?.optJSONObject("vals")
                val on = v?.optBoolean("on") ?: false
                val p = v?.opt("power") as? Number
                val text = when {
                    !online -> "не на зв'язку"
                    on -> if (p != null) fmtW(p.toDouble()) else "увімкнено"
                    else -> "вимкнено"
                }
                Brief(d.key, d.name, online && on, text, online, true)
            }
            "esp" -> {
                val comps = st?.optJSONObject("state")?.optJSONArray("comps") ?: JSONArray()
                val list = (0 until comps.length()).mapNotNull { comps.optJSONObject(it) }
                val out = list.firstOrNull { it.optString("t") in OUT }
                val on = out?.optBoolean("on") ?: false
                val climate = list.firstOrNull { !it.optDouble("temp").isNaN() }?.let { c ->
                    val hum = c.optDouble("hum")
                    fmt1(c.optDouble("temp")) + " °C" + if (!hum.isNaN()) " · " + hum.roundToInt() + " %" else ""
                }
                val text = when {
                    !online -> "не на зв'язку"
                    climate != null && out == null -> climate
                    climate != null -> (if (on) "увімк. · " else "вимк. · ") + climate
                    out != null -> if (on) "увімкнено" else "вимкнено"
                    else -> "на зв'язку"
                }
                Brief(d.key, d.name, online && on, text, online, out != null)
            }
            else -> Brief(d.key, d.name, false, if (online) "на зв'язку" else "", online, false)
        }
    }

    private fun fmtW(w: Double) = if (abs(w) >= 1000) "%.2f кВт".format(w / 1000) else "${w.roundToInt()} Вт"
    private fun fmt1(v: Double) = if (v == v.roundToInt().toDouble()) v.roundToInt().toString() else "%.1f".format(v)

    /** Поточний стан (з живого з'єднання або з кешу). */
    fun brief(ctx: Context, key: String): Brief? {
        val link = ctx.hub.link
        val d = link.devices.value.firstOrNull { it.key == key }
        if (d != null && link.states.containsKey(key)) return compute(d, link.states[key])
        val cache = runCatching { JSONObject(prefs(ctx).getString("cache", "{}")!!) }.getOrDefault(JSONObject())
        return cache.optJSONObject(key)?.let { Brief.of(key, it) } ?: d?.let { compute(it, null) }
    }

    private fun saveCache(ctx: Context) {
        val link = ctx.hub.link
        val j = runCatching { JSONObject(prefs(ctx).getString("cache", "{}")!!) }.getOrDefault(JSONObject())
        for (d in link.devices.value) if (link.states.containsKey(d.key)) j.put(d.key, compute(d, link.states[d.key]).json())
        prefs(ctx).edit().putString("cache", j.toString()).apply()
    }

    private fun prefs(ctx: Context) = ctx.getSharedPreferences(PREF, Context.MODE_PRIVATE)

    fun keys(ctx: Context, id: Int): List<String> =
        prefs(ctx).getString("w$id", "")!!.split("\n").filter { it.isNotBlank() }

    fun setKeys(ctx: Context, id: Int, keys: List<String>) =
        prefs(ctx).edit().putString("w$id", keys.joinToString("\n")).apply()

    fun forget(ctx: Context, ids: IntArray) {
        val e = prefs(ctx).edit()
        ids.forEach { e.remove("w$it") }
        e.apply()
    }

    // ---- малювання

    fun updateAll(ctx: Context) {
        val m = AppWidgetManager.getInstance(ctx)
        m.getAppWidgetIds(ComponentName(ctx, DeviceWidget::class.java)).forEach { m.updateAppWidget(it, device(ctx, it)) }
        m.getAppWidgetIds(ComponentName(ctx, GroupWidget::class.java)).forEach { m.updateAppWidget(it, group(ctx, it)) }
    }

    private fun openApp(ctx: Context): PendingIntent = PendingIntent.getActivity(
        ctx, 0, Intent(ctx, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
    )

    private fun toggleIntent(ctx: Context, id: Int, row: Int, key: String, cls: Class<*>): PendingIntent =
        PendingIntent.getBroadcast(
            ctx, id * 10 + row,
            Intent(ctx, cls).setAction(ACTION_TOGGLE).putExtra("key", key).setData(Uri.parse("hub://toggle/$id/$row")),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )

    private fun subText(b: Brief) = errors[b.key] ?: if (b.key in busy) "…" else b.text

    fun device(ctx: Context, id: Int): RemoteViews {
        val v = RemoteViews(ctx.packageName, R.layout.widget_device)
        val key = keys(ctx, id).firstOrNull()
        val b = key?.let { brief(ctx, it) }
        if (b == null) {
            v.setTextViewText(R.id.name, "Хаб")
            v.setTextViewText(R.id.sub, if (key == null) "налаштуй віджет" else "немає даних")
            v.setInt(R.id.dot, "setBackgroundResource", R.drawable.w_dot_off)
            v.setOnClickPendingIntent(R.id.root, openApp(ctx))
            return v
        }
        v.setTextViewText(R.id.name, b.name)
        v.setTextViewText(R.id.sub, subText(b))
        v.setInt(R.id.dot, "setBackgroundResource", if (b.on) R.drawable.w_dot_on else R.drawable.w_dot_off)
        v.setOnClickPendingIntent(R.id.root, if (b.toggle) toggleIntent(ctx, id, 0, b.key, DeviceWidget::class.java) else openApp(ctx))
        return v
    }

    private val ROWS = listOf(
        intArrayOf(R.id.row1, R.id.name1, R.id.sub1, R.id.dot1), intArrayOf(R.id.row2, R.id.name2, R.id.sub2, R.id.dot2),
        intArrayOf(R.id.row3, R.id.name3, R.id.sub3, R.id.dot3), intArrayOf(R.id.row4, R.id.name4, R.id.sub4, R.id.dot4),
        intArrayOf(R.id.row5, R.id.name5, R.id.sub5, R.id.dot5), intArrayOf(R.id.row6, R.id.name6, R.id.sub6, R.id.dot6),
    )
    const val MAX_GROUP = 6

    fun group(ctx: Context, id: Int): RemoteViews {
        val v = RemoteViews(ctx.packageName, R.layout.widget_group)
        v.setTextViewText(R.id.title, ctx.hub.link.conf.value.name.ifBlank { "Хаб" })
        v.setOnClickPendingIntent(R.id.title, openApp(ctx))
        val keys = keys(ctx, id)
        v.setViewVisibility(R.id.empty, if (keys.isEmpty()) View.VISIBLE else View.GONE)
        ROWS.forEachIndexed { i, r ->
            val b = keys.getOrNull(i)?.let { brief(ctx, it) }
            if (b == null) { v.setViewVisibility(r[0], View.GONE); return@forEachIndexed }
            v.setViewVisibility(r[0], View.VISIBLE)
            v.setTextViewText(r[1], b.name)
            v.setTextViewText(r[2], subText(b))
            v.setViewVisibility(r[3], if (b.toggle) View.VISIBLE else View.INVISIBLE)
            v.setInt(r[3], "setBackgroundResource", if (b.on) R.drawable.w_dot_on else R.drawable.w_dot_off)
            v.setOnClickPendingIntent(r[0], if (b.toggle) toggleIntent(ctx, id, i + 1, b.key, GroupWidget::class.java) else openApp(ctx))
        }
        return v
    }

    // ---- дії

    /** Перемкнути пристрій через хаб (за потреби — коротко підключившись). */
    suspend fun toggle(ctx: Context, key: String) {
        val link = ctx.hub.link
        busy += key
        errors.remove(key)
        updateAll(ctx)
        val r = link.withLink(10_000) {
            val before = link.states[key]?.toString()
            link.request(JSONObject().put("t", "switch").put("key", key).put("on", JSONObject.NULL)).getOrThrow()
            // дочекатися нового стану від хаба
            val until = System.currentTimeMillis() + 3000
            while (System.currentTimeMillis() < until && link.states[key]?.toString() == before) delay(100)
        }
        busy -= key
        r.exceptionOrNull()?.let { e ->
            errors[key] = "немає зв'язку"
            withContext(Dispatchers.Main) { Toast.makeText(ctx, e.message ?: "Хаб недоступний", Toast.LENGTH_SHORT).show() }
        }
        saveCache(ctx)
        updateAll(ctx)
        if (errors.containsKey(key)) ctx.hub.scope.launch {
            delay(5000)
            errors.remove(key)
            updateAll(ctx)
        }
    }

    /** Віджет щойно додали / час оновитись: якщо живого з'єднання немає — коротко взяти свіжий стан. */
    fun refresh(ctx: Context) {
        val app = ctx.hub
        if (app.link.status.value.connected) return
        app.scope.launch {
            app.link.withLink(10_000) { delay(1500) }
            saveCache(ctx)
            updateAll(ctx)
        }
    }

    const val ACTION_TOGGLE = "ua.madeisy.hub.TOGGLE"
}

abstract class BaseWidget : AppWidgetProvider() {
    override fun onReceive(ctx: Context, intent: Intent) {
        if (intent.action == Widgets.ACTION_TOGGLE) {
            val key = intent.getStringExtra("key") ?: return
            val pr = goAsync()
            ctx.hub.scope.launch {
                try { Widgets.toggle(ctx, key) } finally { pr.finish() }
            }
            return
        }
        super.onReceive(ctx, intent)
    }

    override fun onUpdate(ctx: Context, m: AppWidgetManager, ids: IntArray) {
        Widgets.updateAll(ctx)
        Widgets.refresh(ctx)
    }

    override fun onDeleted(ctx: Context, ids: IntArray) = Widgets.forget(ctx, ids)
}

class DeviceWidget : BaseWidget()
class GroupWidget : BaseWidget()
