package app.codexlink.remote

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper

class ConnectionService : Service() {
    companion object {
        @Volatile var pending: List<Profile>? = null
        private const val CHANNEL = "private-connection"
        private const val NOTIFICATION = 71
    }

    private var current: String? = null
    private val notifications = Handler(Looper.getMainLooper())
    private val updateNotice = Runnable { publishNotification() }
    private val observe: (ConnectionState) -> Unit = { scheduleNotification() }

    override fun onCreate() {
        super.onCreate()
        getSystemService(NotificationManager::class.java).createNotificationChannel(
            NotificationChannel(CHANNEL, "电脑私人连接", NotificationManager.IMPORTANCE_LOW),
        )
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == "disconnect") {
            current = null
            notifications.removeCallbacks(updateNotice)
            Connection.disconnect()
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
            return START_NOT_STICKY
        }
        val starting = "正在连接电脑"
        val note = notification(starting)
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(NOTIFICATION, note, ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE)
        } else {
            startForeground(NOTIFICATION, note)
        }
        current = starting
        Connection.remove(observe)
        Connection.observe(observe)
        val config = pending.also { pending = null }
        if (config != null) Connection.connect(this, config)
        else if (Connection.state.stage == "ready") {
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
        }
        return START_NOT_STICKY
    }

    private fun scheduleNotification() {
        if (current == null) return
        notifications.removeCallbacks(updateNotice)
        notifications.postDelayed(updateNotice, 300)
    }

    private fun publishNotification() {
        if (current == null) return
        val next = Connection.state.message
        if (current == next) return
        current = next
        getSystemService(NotificationManager::class.java).notify(NOTIFICATION, notification(next))
    }

    private fun notification(message: String): Notification {
        val flags = PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        val open = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java), flags)
        val stop = PendingIntent.getService(this, 1,
            Intent(this, ConnectionService::class.java).setAction("disconnect"), flags)
        return Notification.Builder(this, CHANNEL)
            .setSmallIcon(R.drawable.ic_connection)
            .setColor(0xff367553.toInt())
            .setContentTitle("Codex Link")
            .setContentText(message)
            .setContentIntent(open)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .addAction(Notification.Action.Builder(null, "断开连接", stop).build())
            .build()
    }

    override fun onDestroy() {
        current = null
        notifications.removeCallbacks(updateNotice)
        Connection.remove(observe)
        Connection.disconnect()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null
}
