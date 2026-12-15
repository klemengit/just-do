package si.home.todoadd

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject

class Prefs(ctx: Context) {
    private val sp = ctx.applicationContext.getSharedPreferences("todoadd", Context.MODE_PRIVATE)

    var server: String
        get() = sp.getString("server", "") ?: ""
        set(v) = sp.edit().putString("server", v).apply()

    var token: String?
        get() = sp.getString("token", null)
        set(v) = sp.edit().putString("token", v).apply()

    var username: String?
        get() = sp.getString("username", null)
        set(v) = sp.edit().putString("username", v).apply()

    var defaultListId: String?
        get() = sp.getString("default_list", null)
        set(v) = sp.edit().putString("default_list", v).apply()

    val loggedIn get() = !token.isNullOrEmpty() && server.isNotEmpty()

    var lists: List<TodoList>
        get() = try {
            Models.parseLists(sp.getString("lists", "[]") ?: "[]")
        } catch (e: Exception) {
            emptyList()
        }
        set(v) = sp.edit().putString("lists", Models.listsToJson(v)).apply()

    var stores: List<String>
        get() = try {
            Models.parseStores(sp.getString("stores", "[]") ?: "[]")
        } catch (e: Exception) {
            emptyList()
        }
        set(v) = sp.edit().putString("stores", JSONArray(v).toString()).apply()

    /** List for the tile and share: the chosen default, else first shopping list, else first list. */
    fun resolveDefaultList(): TodoList? {
        val all = lists
        return all.firstOrNull { it.id == defaultListId }
            ?: all.firstOrNull { it.isShopping }
            ?: all.firstOrNull()
    }

    fun widgetList(widgetId: Int): String? = sp.getString("widget_$widgetId", null)

    fun setWidgetList(widgetId: Int, listId: String) =
        sp.edit().putString("widget_$widgetId", listId).apply()

    fun removeWidget(widgetId: Int) = sp.edit().remove("widget_$widgetId").apply()

    /** Store last used for an item with this text (case-insensitive). */
    fun lastStoreFor(text: String): String? {
        val raw = sp.getString("store_memory", null) ?: return null
        return try {
            JSONObject(raw).optString(text.trim().lowercase(), "").ifEmpty { null }
        } catch (e: Exception) {
            null
        }
    }

    fun rememberStore(text: String, store: String?) {
        if (store == null) return
        val o = try {
            JSONObject(sp.getString("store_memory", "{}") ?: "{}")
        } catch (e: Exception) {
            JSONObject()
        }
        val key = text.trim().lowercase()
        o.remove(key) // re-insert so it counts as newest
        o.put(key, store)
        while (o.length() > 300) {
            o.remove(o.keys().next())
        }
        sp.edit().putString("store_memory", o.toString()).apply()
    }

    fun logout() {
        sp.edit().remove("token").remove("username").apply()
    }
}
