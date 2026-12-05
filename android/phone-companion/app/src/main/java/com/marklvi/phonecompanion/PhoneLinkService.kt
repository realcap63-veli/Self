package com.marklvi.phonecompanion

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat
import java.io.IOException
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

class PhoneLinkService : Service() {
    private val worker = Executors.newSingleThreadExecutor()
    private val running = AtomicBoolean(false)
    @Volatile private var accessToken = ""

    override fun onCreate() {
        super.onCreate()
        createChannels()
        startForeground(LINK_NOTIFICATION_ID, linkNotification())
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (running.compareAndSet(false, true)) worker.execute { pollCommands() }
        return START_STICKY
    }

    private fun pollCommands() {
        val store = PhoneStore(this)
        if (store.baseUrl.isBlank() || store.deviceToken.isBlank()) {
            stopSelf()
            return
        }
        while (running.get()) {
            try {
                if (accessToken.isBlank()) {
                    accessToken = PhoneApi.login(store)
                    sharedAccessToken = accessToken
                }
                val response = PhoneApi.nextCommand(store, accessToken)
                val command = response.optJSONObject("command") ?: continue
                handleCommand(command)
            } catch (e: IOException) {
                Log.w(TAG, "Phone link request failed; retrying", e)
                accessToken = ""
                sharedAccessToken = ""
                if (e.message?.contains("unauthorized", ignoreCase = true) == true) {
                    try {
                        accessToken = PhoneApi.login(store)
                        sharedAccessToken = accessToken
                        updateLinkNotification("Connected to the JARVIS dashboard")
                        continue
                    } catch (loginError: Exception) {
                        Log.w(TAG, "Could not renew phone access", loginError)
                        if (loginError.message?.contains("unauthorized", ignoreCase = true) == true) {
                            updateLinkNotification("Pair again to restore phone access")
                            running.set(false)
                            stopSelf()
                            return
                        }
                    }
                }
                updateLinkNotification("Reconnecting to JARVIS")
                sleepBeforeRetry()
            } catch (e: Exception) {
                Log.e(TAG, "Phone command failed", e)
                updateLinkNotification("Phone command failed; link is still active")
            }
        }
    }

    private fun handleCommand(command: org.json.JSONObject) {
        val action = command.optString("action")
        val callId = command.optString("call_id")
        when (action) {
            "call" -> {
                val target = command.optString("target")
                try {
                    PhoneCallController.placeCall(this, target)
                    updateLinkNotification("Call request sent to Android")
                } catch (e: Exception) {
                    Log.e(TAG, "Could not place outgoing call", e)
                    updateLinkNotification("Call failed: ${e.message ?: "check permissions"}")
                }
            }
            "answer" -> PhoneCallController.answer(callId)
            "busy" -> PhoneCallController.sayBusy(this, callId)
            "decline" -> PhoneCallController.decline(callId)
        }
    }

    private fun sleepBeforeRetry() {
        try {
            Thread.sleep(2_000)
        } catch (_: InterruptedException) {
            Thread.currentThread().interrupt()
        }
    }

    private fun createChannels() {
        if (Build.VERSION.SDK_INT < 26) return
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel(LINK_CHANNEL, "Phone link", NotificationManager.IMPORTANCE_LOW)
                .apply { description = "Keeps JARVIS connected to this phone." },
        )
        manager.createNotificationChannel(
            NotificationChannel(CALL_CHANNEL, "Incoming calls", NotificationManager.IMPORTANCE_HIGH)
                .apply {
                    description = "Shows incoming calls handled by JARVIS Phone Link."
                    lockscreenVisibility = Notification.VISIBILITY_PRIVATE
                },
        )
    }

    private fun linkNotification(text: String = "Connected to the JARVIS dashboard") =
        NotificationCompat.Builder(this, LINK_CHANNEL)
            .setSmallIcon(android.R.drawable.sym_action_call)
            .setContentTitle("JARVIS Phone Link")
            .setContentText(text)
            .setOngoing(true)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .setContentIntent(
                PendingIntent.getActivity(
                    this,
                    0,
                    Intent(this, MainActivity::class.java),
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
                ),
            )
            .build()

    private fun updateLinkNotification(text: String) {
        getSystemService(NotificationManager::class.java)
            .notify(LINK_NOTIFICATION_ID, linkNotification(text))
    }

    override fun onDestroy() {
        running.set(false)
        worker.shutdownNow()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    companion object {
        private const val TAG = "JarvisPhoneLink"
        private const val LINK_NOTIFICATION_ID = 101
        private const val CALL_NOTIFICATION_ID = 102
        private const val LINK_CHANNEL = "jarvis_phone_link"
        private const val CALL_CHANNEL = "jarvis_phone_calls"
        private val eventWorker = Executors.newSingleThreadExecutor()
        @Volatile private var sharedAccessToken = ""

        fun postEvent(
            context: Context,
            event: String,
            callId: String,
            caller: String? = null,
        ) {
            val appContext = context.applicationContext
            eventWorker.execute {
                try {
                    val store = PhoneStore(appContext)
                    if (store.deviceToken.isBlank()) return@execute
                    var token = sharedAccessToken
                    if (token.isBlank()) {
                        token = PhoneApi.login(store)
                        sharedAccessToken = token
                    }
                    try {
                        PhoneApi.postEvent(store, token, event, callId, caller)
                    } catch (e: IOException) {
                        if (e.message?.contains("unauthorized", ignoreCase = true) != true) throw e
                        token = PhoneApi.login(store)
                        sharedAccessToken = token
                        PhoneApi.postEvent(store, token, event, callId, caller)
                    }
                } catch (e: Exception) {
                    Log.e(TAG, "Could not report call event '$event'", e)
                }
            }
        }

        fun showCall(context: Context, callId: String, caller: String, incoming: Boolean) {
            val intent = Intent(context, CallActivity::class.java)
                .putExtra(CallActivity.EXTRA_CALL_ID, callId)
                .putExtra(CallActivity.EXTRA_CALLER, caller)
                .putExtra(CallActivity.EXTRA_INCOMING, incoming)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
            val pending = PendingIntent.getActivity(
                context,
                callId.hashCode(),
                intent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            val notification = NotificationCompat.Builder(context, CALL_CHANNEL)
                .setSmallIcon(android.R.drawable.sym_action_call)
                .setContentTitle(if (incoming) "Incoming call" else "Call in progress")
                .setContentText(caller)
                .setCategory(NotificationCompat.CATEGORY_CALL)
                .setPriority(NotificationCompat.PRIORITY_MAX)
                .setOngoing(true)
                .setFullScreenIntent(pending, true)
                .setContentIntent(pending)
                .build()
            context.getSystemService(NotificationManager::class.java)
                .notify(CALL_NOTIFICATION_ID, notification)
        }

        fun clearIncomingCall(context: Context) {
            context.getSystemService(NotificationManager::class.java)
                .cancel(CALL_NOTIFICATION_ID)
        }
    }
}
