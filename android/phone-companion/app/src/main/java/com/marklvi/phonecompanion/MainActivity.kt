package com.marklvi.phonecompanion

import android.Manifest
import android.app.Activity
import android.app.role.RoleManager
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.view.ViewGroup
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.core.content.ContextCompat
import java.util.concurrent.Executors

class MainActivity : Activity() {
    private val worker = Executors.newSingleThreadExecutor()
    private lateinit var addressInput: EditText
    private lateinit var pinInput: EditText
    private lateinit var targetInput: EditText
    private lateinit var status: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val store = PhoneStore(this)
        addressInput = editText("Dashboard URL (LAN or Tailscale)")
        addressInput.setText(store.baseUrl)
        pinInput = editText("One-time pairing code")
        pinInput.isSingleLine = true
        targetInput = editText("Contact name or phone number")
        status = TextView(this).apply { textSize = 15f }

        val content = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(24, 28, 24, 28)
        }
        content.addView(TextView(this).apply {
            text = "JARVIS Phone Link"
            textSize = 24f
        })
        content.addView(TextView(this).apply {
            text = "Pair over your LAN or Tailscale. Android SIM calls stay on your carrier; no Twilio service is used."
            textSize = 15f
        })
        content.addView(TextView(this).apply {
            text = "For Tailscale, use the PC's 100.x address and port 8000 when dashboard HTTPS is off. Do not expose the dashboard port to the public internet."
            textSize = 14f
            setPadding(0, 12, 0, 8)
        })
        content.addView(addressInput, fieldParams())
        content.addView(pinInput, fieldParams())
        content.addView(button("Pair phone") { pairPhone() })
        content.addView(button("Grant call and contact permissions") { requestPhonePermissions() })
        content.addView(button("Make JARVIS the default phone app") { requestDialerRole() })
        content.addView(button("Start phone link") { startPhoneLink() })
        content.addView(button("Stop phone link") {
            stopService(Intent(this, PhoneLinkService::class.java))
            status.text = "Phone link stopped."
        })
        content.addView(targetInput, fieldParams())
        content.addView(button("Call contact or number") { placeManualCall() })
        content.addView(status, fieldParams())

        setContentView(ScrollView(this).apply { addView(content) })
        intent?.data?.takeIf { it.scheme == "tel" }?.schemeSpecificPart?.let {
            targetInput.setText(it)
        }
        if (store.deviceToken.isNotBlank()) {
            status.text = "Paired. Grant permissions, set this as the default phone app, then start the link."
        } else {
            status.text = "Enter the dashboard URL and a one-time code from JARVIS Remote Control."
        }
    }

    private fun pairPhone() {
        val base = try {
            PhoneStore.normalizeBaseUrl(addressInput.text.toString())
        } catch (e: Exception) {
            showStatus(e.message ?: "The dashboard URL is invalid.")
            return
        }
        val pin = pinInput.text.toString().trim()
        if (pin.isBlank()) {
            showStatus("Enter the one-time pairing code from JARVIS.")
            return
        }
        showStatus("Pairing with JARVIS…")
        worker.execute {
            try {
                val response = PhoneApi.pair(base, pin)
                val token = response.optString("device_token")
                if (!response.optBoolean("ok") || token.isBlank()) {
                    throw IllegalStateException("Dashboard did not create a phone pairing.")
                }
                PhoneStore(this).apply {
                    baseUrl = base
                    deviceToken = token
                }
                runOnUiThread {
                    pinInput.text.clear()
                    showStatus("Paired. Grant permissions, set this as the default phone app, then start the link.")
                }
            } catch (e: Exception) {
                runOnUiThread { showStatus("Pairing failed: ${e.message ?: "connection error"}") }
            }
        }
    }

    private fun requestPhonePermissions() {
        val permissions = mutableListOf(
            Manifest.permission.READ_CONTACTS,
            Manifest.permission.CALL_PHONE,
            Manifest.permission.ANSWER_PHONE_CALLS,
            Manifest.permission.READ_PHONE_STATE,
        )
        if (Build.VERSION.SDK_INT >= 33) permissions.add(Manifest.permission.POST_NOTIFICATIONS)
        val missing = permissions.filter {
            ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
        }
        if (missing.isEmpty()) {
            showStatus("Phone permissions are already granted.")
        } else {
            requestPermissions(missing.toTypedArray(), REQUEST_PHONE_PERMISSIONS)
        }
    }

    private fun requestDialerRole() {
        val manager = getSystemService(RoleManager::class.java)
        if (!manager.isRoleAvailable(RoleManager.ROLE_DIALER)) {
            showStatus("This Android version does not provide the default phone-app role.")
            return
        }
        if (manager.isRoleHeld(RoleManager.ROLE_DIALER)) {
            showStatus("JARVIS Phone Link is already the default phone app.")
            return
        }
        startActivityForResult(manager.createRequestRoleIntent(RoleManager.ROLE_DIALER), REQUEST_DIALER_ROLE)
    }

    private fun startPhoneLink() {
        val store = PhoneStore(this)
        if (store.deviceToken.isBlank()) {
            showStatus("Pair this phone first.")
            return
        }
        if (Build.VERSION.SDK_INT >= 33 && !hasPermission(Manifest.permission.POST_NOTIFICATIONS)) {
            showStatus("Grant notification permission before starting the background phone link.")
            requestPhonePermissions()
            return
        }
        ContextCompat.startForegroundService(this, Intent(this, PhoneLinkService::class.java))
        showStatus("Phone link is connecting. Keep the phone's Tailscale connection active when remote.")
    }

    private fun placeManualCall() {
        if (!hasPermission(Manifest.permission.CALL_PHONE)) {
            showStatus("Grant call permissions first.")
            requestPhonePermissions()
            return
        }
        val target = targetInput.text.toString().trim()
        if (target.isBlank()) {
            showStatus("Enter a contact name or phone number.")
            return
        }
        worker.execute {
            try {
                PhoneCallController.placeCall(this, target)
                runOnUiThread { showStatus("Call request sent to Android Telecom.") }
            } catch (e: Exception) {
                runOnUiThread { showStatus("Call failed: ${e.message ?: "unknown error"}") }
            }
        }
    }

    private fun hasPermission(permission: String): Boolean =
        ContextCompat.checkSelfPermission(this, permission) == PackageManager.PERMISSION_GRANTED

    private fun editText(hintText: String) = EditText(this).apply {
        hint = hintText
        textSize = 16f
        setSingleLine(true)
    }

    private fun button(label: String, onClick: () -> Unit) =
        Button(this).apply {
            text = label
            setOnClickListener { onClick() }
        }

    private fun fieldParams() = LinearLayout.LayoutParams(
        ViewGroup.LayoutParams.MATCH_PARENT,
        ViewGroup.LayoutParams.WRAP_CONTENT,
    )

    private fun showStatus(text: String) {
        status.text = text
    }

    override fun onDestroy() {
        worker.shutdownNow()
        super.onDestroy()
    }

    companion object {
        private const val REQUEST_PHONE_PERMISSIONS = 1
        private const val REQUEST_DIALER_ROLE = 2
    }
}
