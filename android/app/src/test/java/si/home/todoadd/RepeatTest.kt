package si.home.todoadd

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import java.time.LocalDate
import java.time.ZoneId
import java.time.ZonedDateTime

/** Port of web/tests/repeat.test.mjs (rules, labels, first occurrence, phrases) plus the quick-add combination. */
class RepeatTest {
    private val today = LocalDate.of(2026, 11, 16) // Monday

    @Test fun invalidRules() {
        assertNull(Repeat.parseRule("x:1"))
        assertNull(Repeat.parseRule("d:0"))
        assertNull(Repeat.parseRule("d:366"))
        assertNull(Repeat.parseRule("w:1:xx"))
    }

    @Test fun daysAreSorted() = assertEquals(listOf("mo", "th"), Repeat.parseRule("w:2:th,mo")!!.days)

    @Test fun describe() {
        assertEquals("Daily", Repeat.describe("d:1"))
        assertEquals("Every 2 weeks · Mon, Thu", Repeat.describe("w:2:mo,th"))
        assertEquals("Monthly", Repeat.describe("m:1"))
        assertEquals("Yearly", Repeat.describe("y:1"))
    }

    @Test fun firstOccurrence() {
        assertEquals("2026-11-19", Repeat.firstOccurrence("w:1:th,fr", today))
        assertEquals("2026-11-16", Repeat.firstOccurrence("w:1:mo", today))
        assertEquals("2026-11-16", Repeat.firstOccurrence("d:3", today))
    }

    private fun fr(t: String) = Repeat.findRepeat(t)?.rule

    @Test fun phrases() {
        assertEquals("d:3", fr("Water plants every 3 days"))
        assertEquals("d:1", fr("x every day"))
        assertEquals("d:1", fr("x daily"))
        assertEquals("w:1", fr("x every week"))
        assertEquals("w:1", fr("x Weekly"))
        assertEquals("w:1:mo", fr("x every monday"))
        assertEquals("w:1:mo,th", fr("x every mon, thu"))
        assertEquals("w:1:mo,th", fr("x every mon and thu"))
        assertEquals("w:2", fr("x every 2 weeks"))
        assertEquals("w:2", fr("x every other week"))
        assertEquals("m:1", fr("x every month"))
        assertEquals("y:1", fr("x yearly"))
        assertEquals("y:1", fr("x every year"))
        assertNull(fr("x every 400 days"))
        assertNull(fr("everyday things"))
        assertNull(fr("x monday"))
        assertEquals("every 3 days", Repeat.findRepeat("Water plants every 3 days")!!.phrase)
    }

    // QuickDates: same flow as syncDates / addFromInput in web/todo/app.js.
    private val zone = ZoneId.of("Europe/Ljubljana")
    private val now = ZonedDateTime.of(2026, 11, 16, 10, 30, 0, 0, zone)
    private fun q(t: String) = QuickDates.parse(t, now)

    @Test fun dateAndTimeBecomeFields() {
        val d = q("call mom tomorrow at 9")!!
        assertEquals("call mom", d.text)
        assertEquals("2026-11-17", d.due)
        assertEquals("2026-11-17T08:00:00Z", d.remindAt) // 9:00 CET = 08:00 UTC
        assertNull(d.repeat)
        assertEquals("Due Tue 17 Nov · 9:00", d.preview(zone))
    }

    @Test fun repeatIsMaskedBeforeDate() {
        val d = q("water plants every monday")!!
        assertEquals("water plants", d.text)
        assertEquals("w:1:mo", d.repeat)
        assertEquals("2026-11-16", d.due) // first occurrence from today
        assertNull(d.remindAt)
        assertEquals("Due Mon 16 Nov · Weekly · Mon", d.preview(zone))
    }

    @Test fun dateWinsOverRepeatFirstOccurrence() {
        val d = q("gym every monday 21 nov")!!
        assertEquals("w:1:mo", d.repeat)
        assertEquals("2026-11-21", d.due)
    }

    @Test fun nothingFound() {
        assertNull(q("buy milk"))
        assertNull(q(""))
    }

    @Test fun onlyPhraseKeepsText() = assertEquals("tomorrow", q("tomorrow")!!.text)
}
