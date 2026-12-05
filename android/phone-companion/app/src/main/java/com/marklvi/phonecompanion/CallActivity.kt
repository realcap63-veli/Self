package com.marklvi.phonecompanion

import android.app.Activity
import android.os.Bundle
import android.view.ViewGroup
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast

class CallActivity : Activity() {
    private var callId = ""
    private var caller = "Unknown number"
    private var incoming = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        readCallIntent()
        render()
    }

    override fun onNewIntent(intent: android.content.Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        readCallIntent()
        render()
    }

    private fun readCallIntent() {
        callId = intent.getStringExtra(EXTRA_CALL_ID).orEmpty()
        caller = intent.getStringExtra(EXTRA_CALLER) ?: "Unknown number"
        incoming = intent.getBooleanExtra(EXTRA_INCOMING, false)
    }

    private fun render() {
        val active = PhoneCallController.isActive(callId)
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(28, 48, 28, 32)
        }
        root.addView(TextView(this).apply {
            text = if (active) "Call in progress" else if (incoming) "Incoming call" else "Calling"
            textSize = 25f
        })
        root.addView(TextView(this).apply {
            text = caller
            textSize = 20f
            setPadding(0, 20, 0, 24)
        })
        if (active) {
            root.addView(button("End call") {
                PhoneCallController.disconnect(callId)
                finish()
            })
        } else if (incoming) {
            root.addView(button("Answer") {
                if (!PhoneCallController.answer(callId)) showUnavailable()
                finish()
            })
            root.addView(button("Tell them I am busy") {
                if (!PhoneCallController.sayBusy(this, callId)) showUnavailable()
                finish()
            })
            root.addView(button("Decline") {
                if (!PhoneCallController.decline(callId)) showUnavailable()
                finish()
            })
            root.addView(TextView(this).apply {
                text = "The busy message is best-effort: Android may not route it into every carrier call."
                textSize = 14f
                setPadding(0, 18, 0, 0)
            })
        } else {
            root.addView(button("End call") {
                PhoneCallController.disconnect(callId)
                finish()
            })
        }
        setContentView(root)
    }

    private fun button(label: String, onClick: () -> Unit) =
        Button(this).apply {
            text = label
            setOnClickListener { onClick() }
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            )
        }

    private fun showUnavailable() {
        Toast.makeText(this, "That call is no longer available.", Toast.LENGTH_SHORT).show()
    }

    companion object {
        const val EXTRA_CALL_ID = "call_id"
        const val EXTRA_CALLER = "caller"
        const val EXTRA_INCOMING = "incoming"
    }
}
