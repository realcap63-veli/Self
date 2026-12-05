package com.marklvi.phonecompanion

import android.content.Context
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import java.io.IOException
import java.net.URI

class PhoneStore(context: Context) {
    private val preferences = EncryptedSharedPreferences.create(
        context,
        "phone_link",
        MasterKey.Builder(context)
            .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
            .build(),
        EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
        EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
    )

    var baseUrl: String
        get() = preferences.getString("base_url", "") ?: ""
        set(value) = preferences.edit().putString("base_url", value).apply()

    var deviceToken: String
        get() = preferences.getString("device_token", "") ?: ""
        set(value) = preferences.edit().putString("device_token", value).apply()

    fun clear() {
        preferences.edit().clear().apply()
    }

    companion object {
        fun normalizeBaseUrl(raw: String): String {
            val uri = try {
                URI(raw.trim().trimEnd('/'))
            } catch (e: Exception) {
                throw IOException("Enter a valid dashboard address.", e)
            }
            val scheme = uri.scheme?.lowercase()
            val host = uri.host?.lowercase()
            if (scheme !in setOf("http", "https") || host.isNullOrBlank()
                || uri.userInfo != null || uri.query != null || uri.fragment != null
                || (uri.path.isNotEmpty() && uri.path != "/")) {
                throw IOException("Use a dashboard URL such as https://jarvis-pc:8001.")
            }
            if (scheme == "http" && !isPrivateHost(host)) {
                throw IOException("Use HTTPS or a private LAN/Tailscale address for HTTP.")
            }
            return "$scheme://$host${if (uri.port >= 0) ":${uri.port}" else ""}"
        }

        private fun isPrivateHost(host: String): Boolean {
            if (host == "localhost" || host.endsWith(".local")) return true
            val parts = host.split(".")
            if (parts.size != 4) return false
            val octets = parts.map { it.toIntOrNull() ?: return false }
            if (octets.any { it !in 0..255 }) return false
            return octets[0] == 10 ||
                octets[0] == 127 ||
                (octets[0] == 172 && octets[1] in 16..31) ||
                (octets[0] == 192 && octets[1] == 168) ||
                (octets[0] == 100 && octets[1] in 64..127)
        }
    }
}
