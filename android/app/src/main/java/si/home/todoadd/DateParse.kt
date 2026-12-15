package si.home.todoadd

import java.time.DateTimeException
import java.time.Instant
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.ZoneId
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import java.time.temporal.ChronoUnit
import java.util.Locale

/**
 * Natural-language date and time phrases (English). Port of web/todo/dates.js,
 * same rules and same results. `now` and `zone` are parameters so tests are exact.
 */
data class DateMatch(
    val start: Int,
    val end: Int,
    val phrase: String,
    /** YYYY-MM-DD */
    val due: String,
    /** Set when a time was given. */
    val remind: ZonedDateTime?,
    /** End of a time range, else null. */
    val until: ZonedDateTime?,
)

object DateParse {
    private val DAYS = listOf("sun", "mon", "tue", "wed", "thu", "fri", "sat")
    private const val DAY_RE = "mon(?:day)?|tue(?:s|sday)?|wed(?:s|nesday)?|thu(?:r|rs|rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?"
    private const val MONTH_RE = "jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
    private val MONTHS = listOf("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
    private const val L = "(?<![\\w@#])" // not inside a word, not a @store or #tag
    private const val N = "(?<![\\w@#.:/])" // same, and not part of a number like 1.5 or 10:30

    private class Ctx(val now: ZonedDateTime, val zone: ZoneId) {
        val today: LocalDate = now.toLocalDate()
        var tonight = false
    }

    private class Time(
        val h: Int,
        val m: Int,
        val untilH: Int? = null,
        val untilM: Int = 0,
        val ampm: Boolean = false,
        val bare: Boolean = false,
        val prefixed: Boolean = false,
    )

    private class Rule(val re: Regex, val kind: String, val fn: (MatchResult, Ctx) -> Any?)

    private fun jsDow(d: LocalDate) = d.dayOfWeek.value % 7 // Sunday = 0, as in JS

    /** Date for day/month (and optional year, 0 = none); without a year the next one that is not in the past. */
    private fun dm(d: Int, m: Int, y: Int, today: LocalDate): LocalDate? {
        if (m < 0 || m > 11 || d < 1 || d > 31) return null
        var year = if (y != 0) y else today.year
        fun make(yr: Int): LocalDate? =
            try { LocalDate.of(yr, m + 1, d) } catch (e: DateTimeException) { null }
        var r = make(year) ?: return null
        if (y == 0 && r.isBefore(today)) {
            year++
            r = make(year) ?: return null
        }
        return r
    }

    private fun rangeFn(m: MatchResult): Time? {
        val g = m.groups
        val pre = g[1]?.value
        val h1 = g[2]!!.value.toInt()
        val m1s = g[3]?.value
        val a1 = g[4]?.value?.lowercase()
        val h2 = g[5]!!.value.toInt()
        val m2s = g[6]?.value
        val a2 = g[7]?.value?.lowercase()
        val mi1 = m1s?.toInt() ?: 0
        val mi2 = m2s?.toInt() ?: 0
        if (mi1 > 59 || mi2 > 59) return null
        val any = a1 != null || a2 != null
        fun to24(h: Int, ap: String) = (h % 12) + (if (ap == "p") 12 else 0)
        val s: Int
        val e: Int
        if (any) {
            if (h1 < 1 || h1 > 12 || h2 < 1 || h2 > 12) return null
            fun flip(a: String) = if (a == "a") "p" else "a"
            val tries = if (a1 != null && a2 != null) listOf(a1 to a2)
            else if (a2 != null) listOf(a2 to a2, flip(a2) to a2)
            else listOf(a1!! to a1, a1 to flip(a1))
            val ok = tries.firstOrNull { (x, y) -> to24(h1, x) * 60 + mi1 < to24(h2, y) * 60 + mi2 } ?: return null
            s = to24(h1, ok.first)
            e = to24(h2, ok.second)
        } else {
            if (h1 > 23 || h2 > 23 || h1 * 60 + mi1 >= h2 * 60 + mi2) return null
            s = h1
            e = h2
        }
        val bare = !any && m1s == null && m2s == null
        return Time(s, mi1, e, mi2, ampm = any, bare = bare, prefixed = pre != null)
    }

    private fun rx(p: String, ci: Boolean = true) =
        if (ci) Regex(p, RegexOption.IGNORE_CASE) else Regex(p)

    private fun nth(m: MatchResult, i: Int) = m.groups[i]!!.value

    // Each rule: regex, kind ('date' | 'time' | 'rel'), resolver -> LocalDate (date) | Time (time) | ZonedDateTime (rel).
    private val RULES: List<Rule> = listOf(
        Rule(rx("$L(today|tonight|tomorrow|tmrw|tmr)(?!\\w)"), "date") { m, c ->
            val w = nth(m, 1).lowercase()
            c.tonight = w == "tonight"
            if (w == "today" || w == "tonight") c.today else c.today.plusDays(1)
        },
        // "tom" = tomorrow only in lower case, so "Call Tom" stays a name.
        Rule(rx("${L}tom(?!\\w)", false), "date") { _, c -> c.today.plusDays(1) },
        Rule(rx("${L}next\\s+week(?!\\w)"), "date") { _, c ->
            c.today.plusDays(((8 - jsDow(c.today)) % 7).let { if (it == 0) 7 else it }.toLong())
        },
        Rule(rx("$L(?:next\\s+)?($DAY_RE)(?!\\w)"), "date") { m, c ->
            val wd = DAYS.indexOf(nth(m, 1).substring(0, 3).lowercase())
            c.today.plusDays(((wd - jsDow(c.today) + 7) % 7).let { if (it == 0) 7 else it }.toLong())
        },
        Rule(rx("${L}in\\s+(\\d+|an?)\\s+(day|week)s?(?!\\w)"), "date") { m, c ->
            val n = if (nth(m, 1)[0].isDigit()) nth(m, 1).toLong() else 1L
            c.today.plusDays(n * (if (nth(m, 2).lowercase() == "week") 7 else 1))
        },
        Rule(rx("${L}in\\s+(\\d+|an?)\\s*(hours?|hrs?|h|minutes?|mins?)(?!\\w)"), "rel") { m, c ->
            val n = if (nth(m, 1)[0].isDigit()) nth(m, 1).toLong() else 1L
            val min = if (nth(m, 2).lowercase().startsWith("h")) 60L else 1L
            c.now.toInstant().truncatedTo(ChronoUnit.MINUTES).plus(n * min, ChronoUnit.MINUTES).atZone(c.zone)
        },
        Rule(rx("$N(\\d{1,2})(?:st|nd|rd|th)?\\s+($MONTH_RE)\\.?(?:\\s+(\\d{4}))?(?![\\w:/])"), "date") { m, c ->
            dm(nth(m, 1).toInt(), MONTHS.indexOf(nth(m, 2).substring(0, 3).lowercase()), m.groups[3]?.value?.toInt() ?: 0, c.today)
        },
        Rule(rx("$N($MONTH_RE)\\.?\\s+(\\d{1,2})(?:st|nd|rd|th)?(?![\\w:/])(?!\\.\\d)"), "date") { m, c ->
            dm(nth(m, 2).toInt(), MONTHS.indexOf(nth(m, 1).substring(0, 3).lowercase()), 0, c.today)
        },
        Rule(rx("$N(\\d{1,2})\\.(\\d{1,2})\\.(?:(\\d{4})(?!\\d))?(?![\\w:/])", false), "date") { m, c ->
            dm(nth(m, 1).toInt(), nth(m, 2).toInt() - 1, m.groups[3]?.value?.toInt() ?: 0, c.today)
        },
        Rule(rx("$N(\\d{1,2})/(\\d{1,2})(?:/(\\d{4}))?(?![\\w:/])", false), "date") { m, c ->
            dm(nth(m, 1).toInt(), nth(m, 2).toInt() - 1, m.groups[3]?.value?.toInt() ?: 0, c.today)
        },
        // Time range: "5-6pm", "5pm-6pm", "17:00-18:30", "from 5 to 6pm". Bare "17-18" needs "at"/"from" or a date (checked in findDates).
        Rule(
            rx(
                "$N((?:at|from)\\s+|@\\s*)?(\\d{1,2})(?::(\\d{2}))?\\s*(?:([ap])\\.?m\\.?)?(?:\\s*[-\u2013\u2014]\\s*|\\s+(?:to|until|till)\\s+)" +
                    "(\\d{1,2})(?::(\\d{2}))?\\s*(?:([ap])\\.?m\\.?)?(?![\\w:/]|\\.\\d|\\s+(?:$MONTH_RE)(?!\\w))"
            ),
            "time",
        ) { m, _ -> rangeFn(m) },
        Rule(rx("$L(?:(?:at|@)\\s+)?noon(?!\\w)"), "time") { _, _ -> Time(12, 0) },
        Rule(rx("$N(?:(?:at|@)\\s+)?(\\d{1,2})(?::(\\d{2}))?\\s*([ap])\\.?m\\.?(?!\\w)"), "time") { m, _ ->
            val h = nth(m, 1).toInt()
            val mi = m.groups[2]?.value?.toInt() ?: 0
            if (h < 1 || h > 12 || mi > 59) null
            else Time((h % 12) + (if (nth(m, 3).lowercase() == "p") 12 else 0), mi, ampm = true)
        },
        Rule(rx("$N(?:(?:at|@)\\s+)?(\\d{1,2}):(\\d{2})(?![\\w:])"), "time") { m, _ ->
            val h = nth(m, 1).toInt()
            val mi = nth(m, 2).toInt()
            if (h > 23 || mi > 59) null else Time(h, mi)
        },
        Rule(rx("$L(?:at|@)\\s+(\\d{1,2})(?![\\w:.,/]|\\s*(?:st|nd|rd|th)\\b)"), "time") { m, _ ->
            val h = nth(m, 1).toInt()
            if (h > 23) null else Time(h, 0)
        },
    )

    private val GAP = Regex("^[\\s,]*(?:on|at|@)?[\\s,]*$", RegexOption.IGNORE_CASE)

    private class Part(val start: Int, val end: Int, val kind: String, val v: Any, val tonight: Boolean)

    /** All date/time phrases in `text`, in order. */
    fun findDates(text: String, now: ZonedDateTime): List<DateMatch> {
        val ctx = Ctx(now, now.zone)
        val zone = now.zone
        val parts = mutableListOf<Part>()
        for (rule in RULES) {
            for (m in rule.re.findAll(text)) {
                val start = m.range.first
                val end = m.range.last + 1
                if (parts.any { start < it.end && it.start < end }) continue
                ctx.tonight = false
                val v = try { rule.fn(m, ctx) } catch (e: DateTimeException) { null } catch (e: NumberFormatException) { null }
                    ?: continue
                parts.add(Part(start, end, rule.kind, v, ctx.tonight))
            }
        }
        val sorted = parts.sortedBy { it.start }
        val out = mutableListOf<DateMatch>()
        var i = 0
        while (i < sorted.size) {
            val a = sorted[i]
            val b = sorted.getOrNull(i + 1)
            var date: Part? = null
            var time: Part? = null
            var rel: Part? = null
            var end = a.end
            fun take(p: Part) { when (p.kind) { "date" -> date = p; "time" -> time = p; else -> rel = p } }
            take(a)
            if (b != null && a.kind != "rel" && b.kind != "rel" && a.kind != b.kind && GAP.matches(text.substring(a.end, b.start))) {
                take(b)
                end = b.end
                i++
            }
            i++
            val tm = time?.v as Time?
            if (tm != null && tm.bare && !tm.prefixed && date == null) continue // "2-3 items", "page 5-6"
            val due: String
            var remind: ZonedDateTime? = null
            var until: ZonedDateTime? = null
            fun upto(day: LocalDate, h: Int): ZonedDateTime =
                day.atStartOfDay().plusHours((tm!!.untilH!! + (h - tm.h)).toLong()).plusMinutes(tm.untilM.toLong()).atZone(zone)
            if (rel != null) {
                remind = rel!!.v as ZonedDateTime
                due = remind.toLocalDate().toString()
            } else if (date != null) {
                val d = date!!.v as LocalDate
                due = d.toString()
                if (tm != null) {
                    var h = tm.h
                    if (date!!.tonight && !tm.ampm && h >= 1 && h < 12) h += 12
                    remind = LocalDateTime.of(d, java.time.LocalTime.MIDNIGHT).plusHours(h.toLong()).plusMinutes(tm.m.toLong()).atZone(zone)
                    if (tm.untilH != null) until = upto(d, h)
                }
            } else {
                tm!!
                var at = ctx.today.atStartOfDay().plusHours(tm.h.toLong()).plusMinutes(tm.m.toLong()).atZone(zone)
                if (!at.isAfter(now)) at = at.toLocalDate().plusDays(1).atStartOfDay().plusHours(tm.h.toLong()).plusMinutes(tm.m.toLong()).atZone(zone)
                remind = at
                due = at.toLocalDate().toString()
                if (tm.untilH != null) until = upto(at.toLocalDate(), tm.h)
            }
            out.add(DateMatch(a.start, end, text.substring(a.start, end), due, remind, until))
        }
        return out
    }

    /** First phrase whose lower-cased text is not in `dropped`, else null. */
    fun parseDate(text: String, now: ZonedDateTime, dropped: Set<String> = emptySet()): DateMatch? =
        findDates(text, now).firstOrNull { it.phrase.lowercase() !in dropped }

    /** `text` without the matched phrase, spaces collapsed; the original text when nothing would be left. */
    fun stripPhrase(text: String, m: DateMatch?): String {
        if (m == null) return text.trim()
        val s = "${text.substring(0, m.start)} ${text.substring(m.end)}".replace(Regex("\\s+"), " ").trim()
        return s.ifEmpty { text.trim() }
    }
}

/** Repeat rule "<unit>:<n>[:<extra>]", unit d, w, m, y and n 1..365. Port of web/todo/repeat.js. */
data class RepeatRule(val unit: Char, val n: Int, val days: List<String>? = null, val dom: Int? = null)

data class RepeatMatch(val start: Int, val end: Int, val phrase: String, val rule: String)

object Repeat {
    val WEEKDAYS = listOf("mo", "tu", "we", "th", "fr", "sa", "su") // Monday first
    private val NAMES = mapOf("mo" to "Mon", "tu" to "Tue", "we" to "Wed", "th" to "Thu", "fr" to "Fri", "sa" to "Sat", "su" to "Sun")

    /** Rule string to rule, or null when invalid. */
    fun parseRule(s: String?): RepeatRule? {
        if (s == null) return null
        val p = s.split(":")
        if (p.size < 2 || p.size > 3 || p[0].length != 1 || p[0][0] !in "dwmy") return null
        if (!Regex("^\\d+$").matches(p[1])) return null
        val n = p[1].toIntOrNull() ?: return null
        if (n < 1 || n > 365) return null
        val unit = p[0][0]
        var days: List<String>? = null
        var dom: Int? = null
        if (p.size == 3) {
            if (unit == 'w') {
                val ds = p[2].split(",")
                if (ds.any { it !in WEEKDAYS } || ds.toSet().size != ds.size) return null
                days = WEEKDAYS.filter { it in ds }
            } else if (unit == 'm') {
                if (!Regex("^\\d+$").matches(p[2])) return null
                val v = p[2].toIntOrNull() ?: return null
                if (v < 1 || v > 31) return null
                dom = v
            } else return null
        }
        return RepeatRule(unit, n, days, dom)
    }

    fun formatRule(r: RepeatRule): String {
        var s = "${r.unit}:${r.n}"
        if (r.unit == 'w' && !r.days.isNullOrEmpty()) s += ":" + WEEKDAYS.filter { it in r.days }.joinToString(",")
        if (r.unit == 'm' && r.dom != null) s += ":${r.dom}"
        return s
    }

    /** Short label: "Daily", "Every 2 weeks · Mon, Thu", "Monthly", "Yearly". */
    fun describe(rule: String): String {
        val r = parseRule(rule) ?: return ""
        val word = when (r.unit) { 'd' -> "day"; 'w' -> "week"; 'm' -> "month"; else -> "year" }
        val adv = when (r.unit) { 'd' -> "Daily"; 'w' -> "Weekly"; 'm' -> "Monthly"; else -> "Yearly" }
        var s = if (r.n == 1) adv else "Every ${r.n} ${word}s"
        if (r.unit == 'w' && !r.days.isNullOrEmpty()) s += " · " + r.days.joinToString(", ") { NAMES[it]!! }
        if (r.unit == 'm' && r.dom != null) s += " · day ${r.dom}"
        return s
    }

    /** First date on or after `today` for a new rule that has no due date yet. */
    fun firstOccurrence(rule: String, today: LocalDate): String {
        val r = parseRule(rule)
        if (r != null && r.unit == 'w' && !r.days.isNullOrEmpty()) {
            for (i in 0L until 7L) {
                val d = today.plusDays(i)
                if (WEEKDAYS[d.dayOfWeek.value - 1] in r.days) return d.toString()
            }
        }
        return today.toString()
    }

    private const val DAY_WORDS = "mon(?:day)?|tue(?:s|sday)?|wed(?:s|nesday)?|thu(?:r|rs|rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?"
    private val DAY_KEYS = listOf("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    private val CI = RegexOption.IGNORE_CASE

    private class Phrase(val re: Regex, val rule: (MatchResult) -> RepeatRule?)

    private val PHRASES = listOf(
        Phrase(Regex("(?<![\\w@#])every\\s+(?:(\\d+|other)\\s+)?(day|week|month|year)s?(?!\\w)", CI)) { m ->
            val g1 = m.groups[1]?.value
            val n = if (g1 == null) 1L else if (g1.lowercase() == "other") 2L else g1.toLongOrNull() ?: Long.MAX_VALUE
            if (n < 1 || n > 365) null
            else RepeatRule(m.groups[2]!!.value[0].lowercaseChar(), n.toInt())
        },
        Phrase(Regex("(?<![\\w@#])(daily|weekly|monthly|yearly)(?!\\w)", CI)) { m ->
            RepeatRule(m.groups[1]!!.value[0].lowercaseChar(), 1)
        },
        Phrase(Regex("(?<![\\w@#])every\\s+((?:$DAY_WORDS)(?:\\s*(?:,|and|&)\\s*(?:$DAY_WORDS))*)(?!\\w)", CI)) { m ->
            val days = Regex("mon|tue|wed|thu|fri|sat|sun").findAll(m.groups[1]!!.value.lowercase())
                .map { WEEKDAYS[DAY_KEYS.indexOf(it.value)] }.toList()
            RepeatRule('w', 1, days)
        },
    )

    /**
     * First repeat phrase in `text` that is not in the lower-cased `dropped` set, else null.
     * "every other week" counts as every 2 weeks.
     */
    fun findRepeat(text: String, dropped: Set<String> = emptySet()): RepeatMatch? {
        var best: RepeatMatch? = null
        for (p in PHRASES) {
            val m = p.re.find(text) ?: continue
            if (m.value.lowercase() in dropped || (best != null && best.start <= m.range.first)) continue
            val r = p.rule(m) ?: continue
            best = RepeatMatch(m.range.first, m.range.last + 1, m.value, formatRule(r))
        }
        return best
    }
}

/** What the quick-add box recognised in a tasks line. */
data class QuickDates(
    /** Text with the date and repeat phrases removed. */
    val text: String,
    val due: String?,
    /** UTC "YYYY-MM-DDTHH:MM:SSZ" when a time was given. */
    val remindAt: String?,
    val repeat: String?,
    val date: DateMatch?,
    val repeatMatch: RepeatMatch?,
) {
    /** One-line preview, e.g. "Due Thu 19 Nov · 9:00 · Weekly · Mon". */
    fun preview(zone: ZoneId): String {
        val parts = mutableListOf<String>()
        if (due != null) parts.add("Due " + LocalDate.parse(due).format(DateTimeFormatter.ofPattern("EEE d MMM", Locale.ENGLISH)))
        date?.remind?.let { r ->
            var t = r.withZoneSameInstant(zone).format(DateTimeFormatter.ofPattern("H:mm", Locale.ENGLISH))
            date.until?.let { t += "-" + it.withZoneSameInstant(zone).format(DateTimeFormatter.ofPattern("H:mm", Locale.ENGLISH)) }
            parts.add(t)
        }
        repeat?.let { parts.add(Repeat.describe(it)) }
        return parts.joinToString(" · ")
    }

    companion object {
        private val ISO = DateTimeFormatter.ofPattern("yyyy-MM-dd'T'HH:mm:ss'Z'")

        /**
         * As the web add box does for tasks lists: the repeat phrase is masked before the date is
         * parsed; with only a repeat, due is its first occurrence from today. Null when nothing is found.
         */
        fun parse(text: String, now: ZonedDateTime): QuickDates? {
            if (text.isEmpty()) return null
            val rfound = Repeat.findRepeat(text)
            val masked = if (rfound != null) text.substring(0, rfound.start) + " ".repeat(rfound.end - rfound.start) + text.substring(rfound.end) else text
            val found = DateParse.parseDate(masked, now)
            if (found == null && rfound == null) return null
            var due: String? = null
            var remind: String? = null
            if (found != null) {
                due = found.due
                remind = found.remind?.let {
                    ISO.format(it.toInstant().truncatedTo(ChronoUnit.SECONDS).atZone(java.time.ZoneOffset.UTC))
                }
            }
            if (rfound != null && due == null) due = Repeat.firstOccurrence(rfound.rule, now.toLocalDate())
            var s = text
            for (m in listOfNotNull(found?.let { it.start to it.end }, rfound?.let { it.start to it.end }).sortedByDescending { it.first }) {
                s = "${s.substring(0, m.first)} ${s.substring(m.second)}"
            }
            s = s.replace(Regex("\\s+"), " ").trim().ifEmpty { text.trim() }
            return QuickDates(s, due, remind, rfound?.rule, found, rfound)
        }
    }
}
