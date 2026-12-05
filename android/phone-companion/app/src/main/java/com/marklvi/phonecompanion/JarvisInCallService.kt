package com.marklvi.phonecompanion

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioManager
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.ContactsContract
import android.telecom.Call
import android.telecom.CallAudioState
import android.telecom.InCallService
import android.telecom.TelecomManager
import android.telecom.VideoProfile
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import android.util.Log
import androidx.core.content.ContextCompat
import android.content.Intent
import java.io.IOException
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap

class JarvisInCallService : InCallService() {
    override fun onCallAdded(call: Call) {
        super.onCallAdded(call)
        if (PhoneStore(this).deviceToken.isNotBlank()) {
            try {
                ContextCompat.startForegroundService(this, Intent(this, PhoneLinkService::class.java))
            } catch (e: Exception) {
                Log.e("JarvisPhoneCalls", "Could not start the phone-link service for this call", e)
            }
        }
        val callId = PhoneCallController.add(this, call)
        val number = call.details.handle?.schemeSpecificPart.orEmpty().ifBlank { "unknown number" }
        val caller = PhoneCallController.callerLabel(this, number)
        val incoming = call.state == Call.STATE_RINGING
        if (incoming) PhoneLinkService.postEvent(this, "incoming", callId, caller)
        PhoneLinkService.showCall(this, callId, caller, incoming)
    }

    override fun onCallRemoved(call: Call) {
        val callId = PhoneCallController.remove(call)
        if (callId != null) {
            PhoneLinkService.postEvent(this, "ended", callId)
            PhoneLinkService.clearIncomingCall(this)
        }
        super.onCallRemoved(call)
    }
}

object PhoneCallController {
    private val calls = ConcurrentHashMap<String, Call>()
    private val ids = ConcurrentHashMap<Call, String>()
    @Volatile private var inCallService: JarvisInCallService? = null
    private val mainHandler = Handler(Looper.getMainLooper())
    private val speakingCalls = ConcurrentHashMap.newKeySet<String>()
    private const val BUSY_MESSAGE =
        "Sorry, I am busy and cannot talk right now. I will call you back later."

    fun add(service: JarvisInCallService, call: Call): String {
        inCallService = service
        val id = UUID.randomUUID().toString()
        calls[id] = call
        ids[call] = id
        return id
    }

    fun remove(call: Call): String? {
        val id = ids.remove(call) ?: return null
        calls.remove(id)
        speakingCalls.remove(id)
        return id
    }

    fun placeCall(context: Context, target: String) {
        val number = resolveNumber(context, target)
        val telecom = context.getSystemService(TelecomManager::class.java)
        telecom.placeCall(Uri.fromParts("tel", number, null), Bundle())
    }

    fun callerLabel(context: Context, number: String): String {
        if (context.checkSelfPermission(android.Manifest.permission.READ_CONTACTS)
            != android.content.pm.PackageManager.PERMISSION_GRANTED) return number
        val lookup = Uri.withAppendedPath(
            ContactsContract.PhoneLookup.CONTENT_FILTER_URI,
            Uri.encode(number),
        )
        return try {
            context.contentResolver.query(
                lookup,
                arrayOf(ContactsContract.PhoneLookup.DISPLAY_NAME),
                null,
                null,
                null,
            )?.use { cursor ->
                if (cursor.moveToFirst()) {
                    cursor.getString(0)?.takeIf { it.isNotBlank() } ?: number
                } else {
                    number
                }
            } ?: number
        } catch (e: SecurityException) {
            Log.w(TAG, "Contacts permission was unavailable while resolving caller")
            number
        }
    }

    fun answer(callId: String): Boolean {
        val call = calls[callId] ?: return false
        if (call.state != Call.STATE_RINGING) return false
        mainHandler.post {
            if (calls[callId] !== call || call.state != Call.STATE_RINGING) return@post
            call.answer(VideoProfile.STATE_AUDIO_ONLY)
            inCallService?.let { PhoneLinkService.postEvent(it, "answered", callId) }
        }
        return true
    }

    fun decline(callId: String): Boolean {
        val call = calls[callId] ?: return false
        if (call.state != Call.STATE_RINGING) return false
        mainHandler.post {
            if (calls[callId] !== call || call.state != Call.STATE_RINGING) return@post
            call.reject(false, null)
            inCallService?.let { PhoneLinkService.postEvent(it, "declined", callId) }
        }
        return true
    }

    fun disconnect(callId: String): Boolean {
        val call = calls[callId] ?: return false
        mainHandler.post { if (calls[callId] === call) call.disconnect() }
        return true
    }

    fun isActive(callId: String): Boolean =
        calls[callId]?.state == Call.STATE_ACTIVE

    fun sayBusy(context: Context, callId: String): Boolean {
        val call = calls[callId] ?: return false
        if (call.state != Call.STATE_RINGING || !speakingCalls.add(callId)) return false
        mainHandler.post {
            val service = inCallService
            if (service == null || calls[callId] !== call || call.state != Call.STATE_RINGING) {
                speakingCalls.remove(callId)
                return@post
            }
            call.answer(VideoProfile.STATE_AUDIO_ONLY)
            service.setAudioRoute(CallAudioState.ROUTE_SPEAKER)
            val audio = context.getSystemService(AudioManager::class.java)
            audio.mode = AudioManager.MODE_IN_COMMUNICATION
            @Suppress("DEPRECATION")
            run { audio.isSpeakerphoneOn = true }
            lateinit var tts: TextToSpeech
            tts = TextToSpeech(context.applicationContext) { status ->
                if (status != TextToSpeech.SUCCESS) {
                    Log.e(TAG, "Text-to-speech could not start the busy message")
                    mainHandler.post { finishBusy(callId, call, audio, tts) }
                    return@TextToSpeech
                }
                tts.setAudioAttributes(
                    AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                        .build(),
                )
                tts.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
                    override fun onStart(utteranceId: String?) {
                        PhoneLinkService.postEvent(context, "busy_message", callId)
                    }

                    override fun onDone(utteranceId: String?) {
                        mainHandler.post { finishBusy(callId, call, audio, tts) }
                    }

                    override fun onError(utteranceId: String?) {
                        mainHandler.post { finishBusy(callId, call, audio, tts) }
                    }
                })
                tts.speak(BUSY_MESSAGE, TextToSpeech.QUEUE_FLUSH, null, callId)
            }
        }
        return true
    }

    private fun finishBusy(callId: String, call: Call, audio: AudioManager, tts: TextToSpeech) {
        if (calls[callId] === call) call.disconnect()
        audio.mode = AudioManager.MODE_NORMAL
        @Suppress("DEPRECATION")
        run { audio.isSpeakerphoneOn = false }
        tts.shutdown()
        speakingCalls.remove(callId)
    }

    private fun resolveNumber(context: Context, target: String): String {
        val candidate = target.trim()
        if (candidate.isBlank()) throw IOException("The call target is empty.")
        if (candidate.all { it.isDigit() || it in "+*#(). -" }
            && candidate.count(Char::isDigit) >= 3) {
            return candidate
        }
        if (context.checkSelfPermission(android.Manifest.permission.READ_CONTACTS)
            != android.content.pm.PackageManager.PERMISSION_GRANTED) {
            throw IOException("Allow contacts access to call a contact by name.")
        }

        val projection = arrayOf(
            ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME,
            ContactsContract.CommonDataKinds.Phone.NUMBER,
        )
        val numbers = mutableSetOf<String>()
        context.contentResolver.query(
            ContactsContract.CommonDataKinds.Phone.CONTENT_URI,
            projection,
            "${ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME} = ?",
            arrayOf(candidate),
            null,
        )?.use { cursor ->
            val numberColumn = cursor.getColumnIndexOrThrow(
                ContactsContract.CommonDataKinds.Phone.NUMBER)
            while (cursor.moveToNext()) {
                cursor.getString(numberColumn)?.trim()?.takeIf { it.isNotBlank() }?.let {
                    numbers.add(it)
                }
            }
        }
        if (numbers.isEmpty()) throw IOException("No contact matched '$candidate'.")
        if (numbers.size > 1) {
            throw IOException("That contact has multiple numbers; say the number to call.")
        }
        return numbers.single()
    }

    companion object {
        private const val TAG = "JarvisPhoneCalls"
    }
}
