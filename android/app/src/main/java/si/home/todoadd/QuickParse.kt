package si.home.todoadd

/** Result of parsing a quick-add line. `stores` is empty when none was given. */
data class Parsed(val text: String, val stores: List<String>) {
    /** Stores joined with ", " as the server expects; null when there is none. */
    val store: String? get() = QuickParse.joinStores(stores)
}

object QuickParse {
    /**
     * Parses `text @store @store` as described in docs/API.md.
     *
     * The trailing run of whitespace-separated tokens that start with `@` and
     * have more than the `@` are the stores. Returns null when the text is
     * empty (for example for an input that is only `@hofer`).
     */
    fun parse(input: String, knownStores: List<String> = emptyList()): Parsed? {
        val trimmed = input.trim()
        if (trimmed.isEmpty()) return null
        val toks = trimmed.split(Regex("\\s+"))
        var n = toks.size
        while (n > 0 && toks[n - 1].length > 1 && toks[n - 1].startsWith("@")) n--
        if (n == toks.size) return Parsed(trimmed, emptyList())
        val text = toks.subList(0, n).joinToString(" ")
        if (text.isEmpty()) return null
        val stores = splitStores(toks.subList(n, toks.size).joinToString(",") {
            resolveStore(it.substring(1).replace(",", ""), knownStores)
        })
        return Parsed(text, stores)
    }

    /** Known spelling if the name matches case-insensitively, else first letter capitalised. */
    fun resolveStore(name: String, knownStores: List<String>): String {
        val known = knownStores.firstOrNull { it.equals(name, ignoreCase = true) }
        if (known != null) return known
        return name.replaceFirstChar { it.uppercaseChar() }
    }

    /** "Lidl, Hofer" -> [Lidl, Hofer]: trimmed, duplicates dropped case-insensitively, order kept. */
    fun splitStores(s: String?): List<String> {
        val out = ArrayList<String>()
        for (part in (s ?: "").split(',')) {
            val n = part.trim()
            if (n.isNotEmpty() && out.none { it.equals(n, ignoreCase = true) }) out.add(n)
        }
        return out
    }

    /** Inverse of [splitStores]; null when there is no store. */
    fun joinStores(list: List<String>): String? =
        splitStores(list.joinToString(",")).joinToString(", ").ifEmpty { null }

    /**
     * The unfinished `@word` at the very end of the text (without the `@`), or
     * null when the last token is finished (trailing space) or is not an `@` token.
     */
    fun partialStore(input: String): String? {
        if (input.isEmpty() || input.last().isWhitespace()) return null
        val token = input.substring(input.indexOfLast { it.isWhitespace() } + 1)
        return if (token.startsWith("@")) token.substring(1) else null
    }

    /** Stores containing [partial] (case-insensitive), prefix matches first. All for an empty [partial]. */
    fun filterStores(stores: List<String>, partial: String?): List<String> {
        if (partial.isNullOrEmpty()) return stores
        val hits = stores.filter { it.contains(partial, ignoreCase = true) }
        return hits.filter { it.startsWith(partial, ignoreCase = true) } +
            hits.filterNot { it.startsWith(partial, ignoreCase = true) }
    }

    /** Replaces the unfinished `@word` at the end with `@store ` (see [partialStore]). */
    fun completeStore(input: String, store: String): String {
        val start = input.indexOfLast { it.isWhitespace() } + 1
        return input.substring(0, start) + "@" + store + " "
    }
}
