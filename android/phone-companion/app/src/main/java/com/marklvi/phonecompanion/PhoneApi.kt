package com.marklvi.phonecompanion

import org.json.JSONObject
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

object PhoneApi {
    fun pair(baseUrl: String, pin: String): JSONObject =
        request(baseUrl, "/api/phone/pair", "POST", JSONObject().put("pin", pin), null)

    fun login(store: PhoneStore): String {
        val result = request(
            store.baseUrl,
            "/api/device-login",
            "POST",
            JSONObject().put("device_token", store.deviceToken),
            null,
        )
        return result.optString("token").takeIf { it.isNotBlank() }
            ?: throw IOException("Dashboard did not return an access token.")
    }

    fun postEvent(
        store: PhoneStore,
        token: String,
        event: String,
        callId: String,
        caller: String? = null,
    ) {
        val body = JSONObject()
            .put("event", event)
            .put("call_id", callId)
        if (caller != null) body.put("caller", caller)
        request(store.baseUrl, "/api/phone/event", "POST", body, token)
    }

    fun nextCommand(store: PhoneStore, token: String): JSONObject =
        request(store.baseUrl, "/api/phone/next", "GET", null, token, 25_000)

    private fun request(
        baseUrl: String,
        path: String,
        method: String,
        body: JSONObject?,
        token: String?,
        readTimeout: Int = 10_000,
    ): JSONObject {
        val connection = URL(baseUrl.trimEnd('/') + path).openConnection() as HttpURLConnection
        try {
            connection.instanceFollowRedirects = false
            connection.requestMethod = method
            connection.connectTimeout = 10_000
            connection.readTimeout = readTimeout
            connection.setRequestProperty("Accept", "application/json")
            if (token != null) connection.setRequestProperty("Authorization", "Bearer $token")
            if (body != null) {
                connection.doOutput = true
                connection.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                connection.outputStream.bufferedWriter(Charsets.UTF_8).use {
                    it.write(body.toString())
                }
            }
            val code = connection.responseCode
            val stream = if (code in 200..299) connection.inputStream else connection.errorStream
            val text = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()
            val result = try {
                JSONObject(text)
            } catch (e: Exception) {
                throw IOException("Dashboard returned an unreadable response (HTTP $code).", e)
            }
            if (code !in 200..299) {
                throw IOException(result.optString("error").ifBlank {
                    "Dashboard request failed (HTTP $code)."
                })
            }
            return result
        } finally {
            connection.disconnect()
        }
    }
}
