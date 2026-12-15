package si.home.todoadd

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class PendingQueueTest {
    private class MemStorage(var data: String? = null) : QueueStorage {
        override fun read() = data
        override fun write(data: String) { this.data = data }
    }

    private fun item(id: String, store: String? = null) = PendingItem(id, "list-1", "milk $id", store, 1000L)

    @Test fun addKeepsOrder() {
        val q = PendingQueue(MemStorage())
        q.add(item("a")); q.add(item("b"))
        assertEquals(listOf("a", "b"), q.snapshot().map { it.id })
    }

    @Test fun duplicateIdIgnored() {
        val q = PendingQueue(MemStorage())
        q.add(item("a")); q.add(item("a"))
        assertEquals(1, q.size())
    }

    @Test fun removeOnlyRemovesThatItem() {
        val q = PendingQueue(MemStorage())
        q.add(item("a")); q.add(item("b"))
        assertTrue(q.remove("a"))
        assertFalse(q.remove("a"))
        assertEquals(listOf("b"), q.snapshot().map { it.id })
    }

    @Test fun survivesRestart() {
        val storage = MemStorage()
        PendingQueue(storage).apply { add(item("a", "Hofer")); add(item("b")) }
        val reloaded = PendingQueue(storage)
        val items = reloaded.snapshot()
        assertEquals(listOf("a", "b"), items.map { it.id })
        assertEquals("Hofer", items[0].store)
        assertNull(items[1].store)
        assertEquals(1000L, items[0].ts)
    }

    @Test fun removalIsPersisted() {
        val storage = MemStorage()
        PendingQueue(storage).apply { add(item("a")); remove("a") }
        assertEquals(0, PendingQueue(storage).size())
    }

    @Test fun corruptStorageStartsEmpty() {
        val q = PendingQueue(MemStorage("{not json"))
        assertEquals(0, q.size())
        q.add(item("a"))
        assertEquals(1, q.size())
    }

    @Test fun snapshotIsACopy() {
        val q = PendingQueue(MemStorage())
        q.add(item("a"))
        val snap = q.snapshot()
        q.add(item("b"))
        assertEquals(1, snap.size)
    }
}
