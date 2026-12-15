package si.home.todoadd

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test
import java.time.ZoneId
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter

/** Port of web/tests/dates.test.mjs. */
class DateParseTest {
    private val zone = ZoneId.of("Europe/Ljubljana")
    private val now = ZonedDateTime.of(2026, 11, 16, 10, 30, 0, 0, zone) // Monday 16 Nov 2026, 10:30 local
    private val hmF = DateTimeFormatter.ofPattern("HH:mm")

    private fun t(text: String, phrase: String, due: String, time: String? = null) {
        val m = DateParse.parseDate(text, now)
        assertNotNull("no match in \"$text\"", m)
        assertEquals(text, phrase, m!!.phrase)
        assertEquals(text, due, m.due)
        assertEquals(text, time, m.remind?.format(hmF))
    }

    private fun none(text: String) = assertNull(text, DateParse.parseDate(text, now))

    private fun r(text: String, phrase: String, due: String, from: String, to: String) {
        val m = DateParse.parseDate(text, now)
        assertNotNull("no match in \"$text\"", m)
        assertEquals(text, phrase, m!!.phrase)
        assertEquals(text, due, m.due)
        assertEquals(text, from, m.remind!!.format(hmF))
        assertEquals(text, to, m.until!!.format(hmF))
        assertEquals(text, due, m.until!!.toLocalDate().toString())
    }

    private fun s(text: String) = DateParse.stripPhrase(text, DateParse.parseDate(text, now))

    @Test fun t1() = t("Call mum today", "today", "2026-11-16", null)
    @Test fun t2() = t("Dinner tonight", "tonight", "2026-11-16", null)
    @Test fun t3() = t("x tomorrow", "tomorrow", "2026-11-17", null)
    @Test fun t4() = t("x tmr", "tmr", "2026-11-17", null)
    @Test fun t5() = t("Call mum tomorrow at 9", "tomorrow at 9", "2026-11-17", "09:00")
    @Test fun t6() = t("Call mum Tomorrow At 9", "Tomorrow At 9", "2026-11-17", "09:00")
    @Test fun t7() = t("x monday", "monday", "2026-11-23", null)
    @Test fun t8() = t("x mon", "mon", "2026-11-23", null)
    @Test fun t9() = t("x wed", "wed", "2026-11-18", null)
    @Test fun t10() = t("x next friday", "next friday", "2026-11-20", null)
    @Test fun t11() = t("fri 17:00", "fri 17:00", "2026-11-20", "17:00")
    @Test fun t12() = t("x in 3 days", "in 3 days", "2026-11-19", null)
    @Test fun t13() = t("x in 2 weeks", "in 2 weeks", "2026-11-30", null)
    @Test fun t14() = t("x in 2 hours", "in 2 hours", "2026-11-16", "12:30")
    @Test fun t15() = t("x in 30 min", "in 30 min", "2026-11-16", "11:00")
    @Test fun t16() = t("x in 14 hours", "in 14 hours", "2026-11-17", "00:30")
    @Test fun t17() = t("x next week", "next week", "2026-11-23", null)
    @Test fun t18() = t("x 21 nov", "21 nov", "2026-11-21", null)
    @Test fun t19() = t("x nov 21", "nov 21", "2026-11-21", null)
    @Test fun t20() = t("x 21st November", "21st November", "2026-11-21", null)
    @Test fun t21() = t("x 21.11.", "21.11.", "2026-11-21", null)
    @Test fun t22() = t("x 21/11", "21/11", "2026-11-21", null)
    @Test fun t23() = t("x 3 nov", "3 nov", "2027-11-03", null)
    @Test fun t24() = t("x 21.11.2027", "21.11.2027", "2027-11-21", null)
    @Test fun t25() = t("x at 5pm", "at 5pm", "2026-11-16", "17:00")
    @Test fun t26() = t("x 5:30pm", "5:30pm", "2026-11-16", "17:30")
    @Test fun t27() = t("x 17:30", "17:30", "2026-11-16", "17:30")
    @Test fun t28() = t("x at 9", "at 9", "2026-11-17", "09:00")
    @Test fun t29() = t("x at 11", "at 11", "2026-11-16", "11:00")
    @Test fun t30() = t("x 9am", "9am", "2026-11-17", "09:00")
    @Test fun t31() = t("x noon", "noon", "2026-11-16", "12:00")
    @Test fun t32() = t("x tomorrow noon", "tomorrow noon", "2026-11-17", "12:00")
    @Test fun t33() = t("x at 5pm tomorrow", "at 5pm tomorrow", "2026-11-17", "17:00")
    @Test fun t34() = t("x tomorrow, 8:15", "tomorrow, 8:15", "2026-11-17", "08:15")
    @Test fun t35() = t("x 21 nov at 5pm", "21 nov at 5pm", "2026-11-21", "17:00")
    @Test fun t36() = t("x tonight at 8", "tonight at 8", "2026-11-16", "20:00")
    @Test fun t37() = t("x today at 9", "today at 9", "2026-11-16", "09:00")
    @Test fun t38() = t("Pay rent on the 1st tomorrow", "tomorrow", "2026-11-17", null)
    @Test fun none39() = none("monogram")
    @Test fun none40() = none("sunny day")
    @Test fun none41() = none("meet at the pub")
    @Test fun none42() = none("at")
    @Test fun none43() = none("Buy 2 at the shop")
    @Test fun none44() = none("1.5 kg flour")
    @Test fun none45() = none("tomorrowland")
    @Test fun none46() = none("Satisfy the client")
    @Test fun none47() = none("32 nov")
    @Test fun none48() = none("31.2.")
    @Test fun none49() = none("in 3 dayz")
    @Test fun none50() = none("x 25:00")
    @Test fun t51() = t("Dentist tom 3pm", "tom 3pm", "2026-11-17", "15:00")
    @Test fun t52() = t("x tom", "tom", "2026-11-17", null)
    @Test fun none53() = none("Call Tom")
    @Test fun none54() = none("Buy tomatoes")
    @Test fun r55() = r("Dentist monday 5-6pm", "monday 5-6pm", "2026-11-23", "17:00", "18:00")
    @Test fun r56() = r("x tomorrow 5pm-6pm", "tomorrow 5pm-6pm", "2026-11-17", "17:00", "18:00")
    @Test fun r57() = r("x tomorrow 5 - 6 pm", "tomorrow 5 - 6 pm", "2026-11-17", "17:00", "18:00")
    @Test fun r58() = r("x fri 17:00-18:30", "fri 17:00-18:30", "2026-11-20", "17:00", "18:30")
    @Test fun r59() = r("x fri 17-18", "fri 17-18", "2026-11-20", "17:00", "18:00")
    @Test fun r60() = r("x at 17-18", "at 17-18", "2026-11-16", "17:00", "18:00")
    @Test fun r61() = r("x from 17-18", "from 17-18", "2026-11-16", "17:00", "18:00")
    @Test fun r62() = r("x tomorrow from 5 to 6pm", "tomorrow from 5 to 6pm", "2026-11-17", "17:00", "18:00")
    @Test fun r63() = r("x tomorrow 9:30-11am", "tomorrow 9:30-11am", "2026-11-17", "09:30", "11:00")
    @Test fun r64() = r("x tomorrow 11-1pm", "tomorrow 11-1pm", "2026-11-17", "11:00", "13:00")
    @Test fun r65() = r("x tomorrow 5pm-6", "tomorrow 5pm-6", "2026-11-17", "17:00", "18:00")
    @Test fun r66() = r("x 21 nov 2-3pm", "21 nov 2-3pm", "2026-11-21", "14:00", "15:00")
    @Test fun none67() = none("Buy 2-3 items")
    @Test fun none68() = none("Read page 5-6")
    @Test fun none69() = none("Score 3-1")
    @Test fun none70() = none("Buy 2 to 3 items")

    @Test fun twoPhrasesFirstWinsDroppingExposesNext() {
        assertEquals(2, DateParse.findDates("Call tomorrow and friday", now).size)
        assertEquals("friday", DateParse.parseDate("Call tomorrow and friday", now, setOf("tomorrow"))!!.phrase)
    }

    @Test fun strip() {
        assertEquals("Call mum", s("Call mum tomorrow at 9"))
        assertEquals("Call mum", s("Call tomorrow at 9 mum"))
        assertEquals("tomorrow", s("tomorrow")) // nothing left: keep the text
        assertEquals("Pay rent", s("  Pay   fri 17:00  rent "))
        assertEquals("Dentist", s("Dentist tom 3pm"))
        assertEquals("Dentist", s("Dentist monday 5-6pm"))
        assertEquals("Dentist ok", s("Dentist 5-6pm monday ok"))
    }

    @Test fun untilIsNullWithoutRange() {
        assertNull(DateParse.parseDate("Call tomorrow at 9", now)!!.until)
        assertNull(DateParse.parseDate("x tomorrow", now)!!.until)
    }

    @Test fun tonightRange() = assertEquals("21:00", DateParse.parseDate("x tonight 7-9", now)!!.until!!.format(hmF))

    @Test fun dateOnlyHasNoRemind() = assertNull(DateParse.parseDate("Pages 21-22 nov", now)!!.remind)
}
