package ua.madeisy.hub

import android.app.Application
import android.content.Context
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import ua.madeisy.hub.widget.Widgets

class HubApplication : Application() {
    val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    lateinit var link: HubLink
        private set

    override fun onCreate() {
        super.onCreate()
        link = HubLink(this, scope)
        Widgets.watch(this)
    }
}

val Context.hub: HubApplication get() = applicationContext as HubApplication

/** Налаштування самого додатка (не хаба). */
object AppPrefs {
    private fun p(ctx: Context) = ctx.getSharedPreferences("app", Context.MODE_PRIVATE)
    /** Фонове з'єднання для сповіщень (увімкнено, доки користувач не вимкне). */
    fun notify(ctx: Context) = p(ctx).getBoolean("notify", true)
    fun setNotify(ctx: Context, on: Boolean) = p(ctx).edit().putBoolean("notify", on).apply()
}
