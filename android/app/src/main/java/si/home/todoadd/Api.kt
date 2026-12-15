package si.home.todoadd

import org.json.JSONObject
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

object Api {
    class Resp(val code: Int, val body: String) {
        val ok get() = code in 200..299
        fun detail(): String = try {
            JSONObject(body).optString("detail", "").ifEmpty { "HTTP $code" }
        } catch (e: Exception) {
            "HTTP $code"
        }
    }

    fun normalizeBase(raw: String): String {
        var s = raw.trim().trimEnd('/')
        if (s.isNotEmpty() && !s.contains("://")) s = "https://$s"
        return s
    }

    /** Throws IOException when the server cannot be reached. */
    fun request(base: String, method: String, path: String, token: String?, body: JSONObject?): Resp {
        val conn = URL(base + path).openConnection() as HttpURLConnection
        try {
            conn.requestMethod = method
            conn.connectTimeout = 10_000
            conn.readTimeout = 15_000
            conn.setRequestProperty("Accept", "application/json")
            if (token != null) conn.setRequestProperty("Authorization", "Bearer $token")
            if (body != null) {
                conn.doOutput = true
                conn.setRequestProperty("Content-Type", "application/json")
                conn.outputStream.use { it.write(body.toString().toByteArray()) }
            }
            val code = conn.responseCode
            val stream = if (code >= 400) conn.errorStream else conn.inputStream
            val text = stream?.bufferedReader()?.use { it.readText() } ?: ""
            return Resp(code, text)
        } finally {
            conn.disconnect()
        }
    }

    fun login(base: String, user: String, password: String, device: String): Resp =
        request(
            base, "POST", "/api/login", null,
            JSONObject().put("username", user).put("password", password).put("device", device),
        )

    fun postItem(base: String, token: String, item: PendingItem): Resp =
        request(
            base, "POST", "/api/items", token,
            JSONObject()
                .put("id", item.id)
                .put("list_id", item.listId)
                .put("text", item.text)
                .put("store", item.store ?: JSONObject.NULL)
                .put("ts", item.ts)
                .also { j ->
                    item.due?.let { j.put("due", it) }
                    item.remindAt?.let { j.put("remind_at", it) }
                    item.repeat?.let { j.put("repeat", it) }
                },
        )
}
