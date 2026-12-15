package si.home.todoadd

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class QuickParseTest {
    private val stores = listOf("Hofer", "Lidl")

    @Test fun storeAtEnd() = assertEquals(Parsed("milk 2l", listOf("Hofer")), QuickParse.parse("milk 2l @hofer", stores))

    @Test fun knownSpellingWinsCaseInsensitive() =
        assertEquals("Lidl", QuickParse.parse("bread @LIDL", stores)?.store)

    @Test fun unknownStoreCapitalised() =
        assertEquals("Spar", QuickParse.parse("eggs @spar", stores)?.store)

    @Test fun unknownStoreKeepsRestOfCase() =
        assertEquals("MPreis", QuickParse.parse("eggs @mPreis", stores)?.store)

    @Test fun noStore() = assertEquals(Parsed("milk", emptyList()), QuickParse.parse("  milk  ", stores))

    @Test fun atInMiddleIsText() =
        assertEquals(Parsed("mail @ana about it", emptyList()), QuickParse.parse("mail @ana about it", stores))

    @Test fun onlyStoreIsIgnored() {
        assertNull(QuickParse.parse("@hofer", stores))
        assertNull(QuickParse.parse("   @hofer  ", stores))
    }

    @Test fun lonelyAtIsText() = assertEquals(Parsed("milk @", emptyList()), QuickParse.parse("milk @", stores))

    @Test fun emptyIgnored() {
        assertNull(QuickParse.parse("", stores))
        assertNull(QuickParse.parse("   ", stores))
    }

    @Test fun trimsTextBeforeStore() =
        assertEquals(Parsed("milk", listOf("Hofer")), QuickParse.parse("  milk   @hofer ", stores))

    @Test fun tabSeparator() = assertEquals(Parsed("milk", listOf("Hofer")), QuickParse.parse("milk\t@hofer", stores))

    @Test fun leadingAtIsText() =
        assertEquals(Parsed("@a milk", listOf("Lidl")), QuickParse.parse("@a milk @lidl", stores))

    @Test fun severalStores() {
        val p = QuickParse.parse("carrots @lidl @hofer", stores)
        assertEquals(Parsed("carrots", listOf("Lidl", "Hofer")), p)
        assertEquals("Lidl, Hofer", p?.store)
    }

    @Test fun duplicatesDropped() =
        assertEquals(listOf("Lidl"), QuickParse.parse("carrots @lidl @LIDL", stores)?.stores)

    @Test fun unknownAndKnownMixed() =
        assertEquals(listOf("Spar", "Hofer"), QuickParse.parse("eggs @spar @hofer", stores)?.stores)

    @Test fun onlyStoresIgnored() = assertNull(QuickParse.parse("@lidl @hofer", stores))

    @Test fun joinSplit() {
        assertEquals(listOf("Lidl", "hofer"), QuickParse.splitStores(" Lidl,hofer , LIDL"))
        assertEquals("Lidl, Hofer", QuickParse.joinStores(listOf("Lidl", "Hofer", "lidl")))
        assertNull(QuickParse.joinStores(emptyList()))
    }

    @Test fun noKnownStores() = assertEquals("Hofer", QuickParse.parse("milk @hofer")?.store)

    @Test fun partialStoreAtEnd() {
        assertEquals("ho", QuickParse.partialStore("carrots @ho"))
        assertEquals("", QuickParse.partialStore("carrots @"))
        assertNull(QuickParse.partialStore("carrots @ho "))
        assertNull(QuickParse.partialStore("carrots"))
        assertNull(QuickParse.partialStore(""))
    }

    @Test fun filterPrefixFirstCaseInsensitive() {
        assertEquals(listOf("Spar", "Aspar"), QuickParse.filterStores(listOf("Hofer", "Aspar", "Spar"), "spar"))
        assertEquals(listOf("Hofer"), QuickParse.filterStores(listOf("Spar", "Hofer"), "HO"))
        val all = listOf("Spar", "Hofer")
        assertEquals(all, QuickParse.filterStores(all, ""))
        assertEquals(all, QuickParse.filterStores(all, null))
    }

    @Test fun completeReplacesPartial() {
        assertEquals("carrots @Hofer ", QuickParse.completeStore("carrots @ho", "Hofer"))
        assertEquals("@Lidl ", QuickParse.completeStore("@", "Lidl"))
    }
}
