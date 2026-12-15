package si.home.todoadd

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream

data class PendingItem(
    val id: String,
    val listId: String,
    val text: String,
    val store: String?,
    val ts: Long,
    val due: String? = null,
    val remindAt: String? = null,
    val repeat: String? = null,
)

private fun JSONObject.optStr(k: String): String? = if (!has(k) || isNull(k)) null else getString(k)

/** Where the queue JSON lives. A file in the app, or memory in tests. */
interface QueueStorage {
    fun read(): String?
    fun write(data: String)
}

class FileQueueStorage(private val file: File) : QueueStorage {
    override fun read(): String? = if (file.exists()) file.readText() else null

    override fun write(data: String) {
        // Write to a temp file, sync, then rename, so a crash never leaves a half file.
        val tmp = File(file.parentFile, file.name + ".tmp")
        FileOutputStream(tmp).use {
            it.write(data.toByteArray())
            it.fd.sync()
        }
        if (!tmp.renameTo(file)) {
            file.delete()
            tmp.renameTo(file)
        }
    }
}

/** Durable list of items waiting to be sent. Thread-safe. */
class PendingQueue(private val storage: QueueStorage) {
    private var items: MutableList<PendingItem>? = null

    @Synchronized
    private fun load(): MutableList<PendingItem> {
        items?.let { return it }
        val list = mutableListOf<PendingItem>()
        try {
            val raw = storage.read()
            if (!raw.isNullOrBlank()) {
                val arr = JSONArray(raw)
                for (i in 0 until arr.length()) {
                    val o = arr.getJSONObject(i)
                    list.add(
                        PendingItem(
                            o.getString("id"),
                            o.getString("list_id"),
                            o.getString("text"),
                            if (o.isNull("store")) null else o.getString("store"),
                            o.getLong("ts"),
                            o.optStr("due"),
                            o.optStr("remind_at"),
                            o.optStr("repeat"),
                        )
                    )
                }
            }
        } catch (e: Exception) {
            // Corrupt file: start empty rather than crash on every open.
        }
        items = list
        return list
    }

    private fun save(list: List<PendingItem>) {
        val arr = JSONArray()
        for (it in list) {
            arr.put(
                JSONObject()
                    .put("id", it.id)
                    .put("list_id", it.listId)
                    .put("text", it.text)
                    .put("store", it.store ?: JSONObject.NULL)
                    .put("ts", it.ts)
                    .put("due", it.due ?: JSONObject.NULL)
                    .put("remind_at", it.remindAt ?: JSONObject.NULL)
                    .put("repeat", it.repeat ?: JSONObject.NULL)
            )
        }
        storage.write(arr.toString())
    }

    /** Adds an item. An item with an id already in the queue is ignored. */
    @Synchronized
    fun add(item: PendingItem) {
        val list = load()
        if (list.any { it.id == item.id }) return
        list.add(item)
        save(list)
    }

    /** Removes the item with this id. Returns false if it was not queued. */
    @Synchronized
    fun remove(id: String): Boolean {
        val list = load()
        val removed = list.removeAll { it.id == id }
        if (removed) save(list)
        return removed
    }

    /** Copy of the queue, oldest first. */
    @Synchronized
    fun snapshot(): List<PendingItem> = load().toList()

    @Synchronized
    fun size(): Int = load().size

    companion object {
        @Volatile
        private var instance: PendingQueue? = null

        fun get(ctx: Context): PendingQueue =
            instance ?: synchronized(this) {
                instance ?: PendingQueue(
                    FileQueueStorage(File(ctx.applicationContext.filesDir, "pending.json"))
                ).also { instance = it }
            }
    }
}
