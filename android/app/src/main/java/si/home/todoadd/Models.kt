package si.home.todoadd

import org.json.JSONArray
import org.json.JSONObject

data class TodoList(val id: String, val name: String, val kind: String, val color: Int? = null) {
    val isShopping get() = kind == "shopping"

    /** Palette index 0..7, same rule as the web app: explicit colour, else a hash of the id. */
    val colorIndex: Int
        get() {
            if (color != null) return ((color % 8) + 8) % 8
            var x = 0L
            for (ch in id) x = (x * 31 + ch.code) and 0xFFFFFFFFL
            return (x % 8).toInt()
        }
}

object Models {
    fun parseLists(json: String): List<TodoList> {
        val arr = JSONArray(json)
        val out = ArrayList<TodoList>()
        for (i in 0 until arr.length()) {
            val o = arr.getJSONObject(i)
            if (o.optBoolean("deleted", false)) continue
            out.add(TodoList(o.getString("id"), o.getString("name"), o.optString("kind", "tasks"),
                if (o.has("color") && !o.isNull("color")) o.optInt("color") else null))
        }
        return out
    }

    fun parseStores(json: String): List<String> {
        val arr = JSONArray(json)
        return (0 until arr.length()).map { arr.getString(it) }
    }

    fun listsToJson(lists: List<TodoList>): String {
        val arr = JSONArray()
        lists.forEach {
            arr.put(JSONObject().put("id", it.id).put("name", it.name).put("kind", it.kind).also { j -> it.color?.let { c -> j.put("color", c) } })
        }
        return arr.toString()
    }
}
