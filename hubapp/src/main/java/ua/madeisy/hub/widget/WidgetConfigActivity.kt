package ua.madeisy.hub.widget

import android.app.Activity
import android.appwidget.AppWidgetManager
import android.content.Intent
import android.os.Bundle
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.widget.Button
import android.widget.CheckBox
import android.widget.CompoundButton
import android.widget.LinearLayout
import android.widget.RadioButton
import android.widget.RadioGroup
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import kotlinx.coroutines.MainScope
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import ua.madeisy.hub.HubDevice
import ua.madeisy.hub.hub

/** Вибір пристрою (або кількох для групи) з тих, що є в хабі. */
class WidgetConfigActivity : Activity() {
    private val scope = MainScope()
    private var widgetId = AppWidgetManager.INVALID_APPWIDGET_ID
    private var isGroup = false
    private lateinit var status: TextView
    private lateinit var list: LinearLayout
    private val picked = linkedSetOf<String>()

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setResult(RESULT_CANCELED)
        widgetId = intent.getIntExtra(AppWidgetManager.EXTRA_APPWIDGET_ID, AppWidgetManager.INVALID_APPWIDGET_ID)
        if (widgetId == AppWidgetManager.INVALID_APPWIDGET_ID) { finish(); return }
        isGroup = AppWidgetManager.getInstance(this).getAppWidgetInfo(widgetId)?.provider?.className?.endsWith("GroupWidget") == true
        picked += Widgets.keys(this, widgetId)

        val root = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(dp(20), dp(16), dp(20), dp(12)) }
        root.addView(TextView(this).apply {
            text = if (isGroup) "Які пристрої показувати (до ${Widgets.MAX_GROUP})?" else "Який пристрій показувати?"
            textSize = 18f
        })
        status = TextView(this).apply { setPadding(0, dp(8), 0, dp(8)) }
        root.addView(status)
        list = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        root.addView(ScrollView(this).apply { addView(list) }, LinearLayout.LayoutParams(MATCH_PARENT, 0, 1f))
        root.addView(Button(this).apply { text = "Готово"; setOnClickListener { save() } },
            LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        setContentView(root, android.view.ViewGroup.LayoutParams(MATCH_PARENT, dp(480)))
        load()
    }

    override fun onDestroy() {
        scope.cancel()
        super.onDestroy()
    }

    private fun load() {
        val link = hub.link
        if (!link.conf.value.configured) {
            status.text = "Спершу відкрий додаток «Хаб» і підключи хаб."
            return
        }
        val have = link.devices.value
        if (have.isNotEmpty()) { show(have); return }
        status.text = "Підключаюсь до хаба…"
        scope.launch {
            val r = link.withLink(15_000) {
                val until = System.currentTimeMillis() + 5000
                while (link.devices.value.isEmpty() && System.currentTimeMillis() < until) delay(100)
                link.devices.value
            }
            r.onSuccess { show(it) }.onFailure { status.text = "Хаб недоступний: ${it.message}" }
        }
    }

    private fun show(all: List<HubDevice>) {
        val devs = all.filter { it.kind != "hub" }
        if (devs.isEmpty()) { status.text = "У хабі ще немає пристроїв."; return }
        status.text = if (isGroup) "Порядок — як позначиш." else ""
        list.removeAllViews()
        if (isGroup) {
            for (d in devs) list.addView(CheckBox(this).apply {
                text = d.name
                isChecked = d.key in picked
                setOnCheckedChangeListener { b: CompoundButton, on ->
                    if (on && picked.size >= Widgets.MAX_GROUP) {
                        b.isChecked = false
                        Toast.makeText(this@WidgetConfigActivity, "Не більше ${Widgets.MAX_GROUP}", Toast.LENGTH_SHORT).show()
                    } else if (on) picked += d.key else picked -= d.key
                }
            })
        } else {
            val g = RadioGroup(this)
            devs.forEachIndexed { i, d ->
                g.addView(RadioButton(this).apply {
                    id = 1000 + i
                    text = d.name
                    isChecked = d.key in picked
                    setOnClickListener { picked.clear(); picked += d.key }
                })
            }
            list.addView(g)
        }
    }

    private fun save() {
        if (picked.isEmpty()) { Toast.makeText(this, "Вибери пристрій", Toast.LENGTH_SHORT).show(); return }
        Widgets.setKeys(this, widgetId, picked.toList())
        Widgets.updateAll(this)
        Widgets.refresh(this)
        setResult(RESULT_OK, Intent().putExtra(AppWidgetManager.EXTRA_APPWIDGET_ID, widgetId))
        finish()
    }
}
