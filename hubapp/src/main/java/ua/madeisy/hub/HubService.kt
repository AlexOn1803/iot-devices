package ua.madeisy.hub

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.Network
import android.os.Build
import android.os.IBinder
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.launch
import java.util.concurrent.atomic.AtomicInteger

/**
 * Фонове з'єднання з хабом: сповіщення правил / термостатів / розкладів і живий стан віджетів.
 * Android вимагає постійне сповіщення для такого сервісу — воно тихе й показує, чи хаб на зв'язку.
 */
class HubService : Service() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private val ids = AtomicInteger(100)

    private val netCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) = hub.link.reconnectNow()
        override fun onLost(network: Network) = hub.link.reconnectNow()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        channels(this)
        val n = status("Підключаюсь до хаба…")
        if (Build.VERSION.SDK_INT >= 34) startForeground(ONGOING, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
        else startForeground(ONGOING, n)
        val link = hub.link
        link.hold()
        (getSystemService(CONNECTIVITY_SERVICE) as ConnectivityManager).registerDefaultNetworkCallback(netCallback)
        scope.launch {
            link.status.combine(link.conf) { s, c -> s to c }.collect { (s, c) ->
                val name = c.name.ifBlank { "Хаб" }
                val text = when {
                    s.connected -> "$name на зв'язку" + if (s.via == Via.RELAY) " (через ретранслятор)" else ""
                    s.error != null -> "$name: ${s.error}"
                    else -> "Підключаюсь до хаба…"
                }
                notifyOrSkip(ONGOING, status(text))
            }
        }
        scope.launch {
            link.notifications.collect { (title, text) -> alert(title, text) }
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int = START_STICKY

    override fun onDestroy() {
        runCatching { (getSystemService(CONNECTIVITY_SERVICE) as ConnectivityManager).unregisterNetworkCallback(netCallback) }
        hub.link.release()
        scope.cancel()
        super.onDestroy()
    }

    private fun openApp(): PendingIntent = PendingIntent.getActivity(
        this, 0, Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
    )

    private fun status(text: String): Notification = Notification.Builder(this, CH_STATUS)
        .setSmallIcon(R.drawable.ic_stat_hub)
        .setContentTitle(text)
        .setContentIntent(openApp())
        .setOngoing(true)
        .setShowWhen(false)
        .build()

    private fun alert(title: String, text: String) {
        val n = Notification.Builder(this, CH_ALERTS)
            .setSmallIcon(R.drawable.ic_stat_hub)
            .setContentTitle(title)
            .setContentText(text)
            .setStyle(Notification.BigTextStyle().bigText(text))
            .setContentIntent(openApp())
            .setAutoCancel(true)
            .build()
        notifyOrSkip(ids.incrementAndGet(), n)
    }

    private fun notifyOrSkip(id: Int, n: Notification) {
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) return
        getSystemService(NotificationManager::class.java).notify(id, n)
    }

    companion object {
        private const val ONGOING = 1
        private const val CH_STATUS = "status"
        private const val CH_ALERTS = "alerts"

        fun channels(ctx: Context) {
            val nm = ctx.getSystemService(NotificationManager::class.java)
            nm.createNotificationChannel(NotificationChannel(CH_STATUS, "З'єднання з хабом", NotificationManager.IMPORTANCE_MIN).apply {
                description = "Тихе сповіщення, поки додаток тримає зв'язок з хабом у фоні"
                setShowBadge(false)
            })
            nm.createNotificationChannel(NotificationChannel(CH_ALERTS, "Сповіщення хаба", NotificationManager.IMPORTANCE_HIGH).apply {
                description = "Правила, термостати й розклади хаба"
            })
        }

        /** Запустити або зупинити фонове з'єднання відповідно до налаштувань. */
        fun sync(ctx: Context) {
            val want = AppPrefs.notify(ctx) && ctx.hub.link.conf.value.configured
            val i = Intent(ctx, HubService::class.java)
            if (want) runCatching { ctx.startForegroundService(i) } else ctx.stopService(i)
        }
    }
}

/** Після перезавантаження телефона / оновлення додатка — знову тримати зв'язок із хабом. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(ctx: Context, intent: Intent) {
        if (intent.action == Intent.ACTION_BOOT_COMPLETED || intent.action == Intent.ACTION_MY_PACKAGE_REPLACED) {
            HubService.sync(ctx)
        }
    }
}
