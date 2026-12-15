package si.home.todoadd

import android.content.Context
import android.content.Intent
import android.content.res.ColorStateList
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.StateListDrawable
import android.view.View
import android.os.Bundle
import android.text.Editable
import android.text.Spanned
import android.text.style.BackgroundColorSpan
import android.text.TextWatcher
import android.view.Gravity
import android.view.KeyEvent
import android.view.ViewGroup
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.AdapterView
import android.widget.BaseAdapter
import android.widget.EditText
import android.widget.HorizontalScrollView
import android.widget.Spinner
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import com.google.android.material.chip.Chip
import com.google.android.material.chip.ChipGroup
import java.time.ZoneId
import java.time.ZonedDateTime
import java.util.UUID

class QuickAddActivity : AppCompatActivity() {
    private lateinit var prefs: Prefs
    private lateinit var input: EditText
    private lateinit var spinner: Spinner
    private lateinit var chips: ChipGroup
    private lateinit var chipScroll: HorizontalScrollView
    private lateinit var confirmation: TextView
    private lateinit var preview: TextView

    private var lists: List<TodoList> = emptyList()
    private var stores: List<String> = emptyList()
    private var selected: TodoList? = null
    private var chipTouched = false
    private var settingChip = false
    /** Unfinished `@word` at the end of the text; chips show only matching stores. */
    private var chipFilter: String? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.setSoftInputMode(
            WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_VISIBLE or
                WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE
        )
        WindowCompat.setDecorFitsSystemWindows(window, false)
        setContentView(R.layout.activity_quick_add)

        // Edge-to-edge: lift the sheet above the keyboard / navigation bar.
        val sheet = findViewById<View>(R.id.sheet)
        val basePad = sheet.paddingBottom
        ViewCompat.setOnApplyWindowInsetsListener(findViewById(R.id.root)) { _, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            // Keyboard up: sheet sits right on it. Otherwise its background runs behind the nav bar.
            val kb = ime.bottom > bars.bottom
            (sheet.layoutParams as android.widget.FrameLayout.LayoutParams).bottomMargin = if (kb) ime.bottom else 0
            sheet.setPadding(sheet.paddingLeft, sheet.paddingTop, sheet.paddingRight, basePad + (if (kb) 0 else bars.bottom))
            sheet.requestLayout()
            WindowInsetsCompat.CONSUMED
        }
        findViewById<View>(R.id.root).setOnClickListener { finish() }

        prefs = Prefs(this)
        if (!prefs.loggedIn) {
            startActivity(Intent(this, MainActivity::class.java))
            finish()
            return
        }

        input = findViewById(R.id.input)
        spinner = findViewById(R.id.list_spinner)
        chips = findViewById(R.id.store_chips)
        chipScroll = findViewById(R.id.store_scroll)
        confirmation = findViewById(R.id.confirmation)
        preview = findViewById(R.id.preview)

        // Prefill from the share target.
        if (intent?.action == Intent.ACTION_SEND) {
            intent.getStringExtra(Intent.EXTRA_TEXT)?.let {
                input.setText(it.trim().replace(Regex("\\s*\\n\\s*"), " "))
                input.setSelection(input.text.length)
            }
        }

        input.addTextChangedListener(object : TextWatcher {
            override fun afterTextChanged(s: Editable?) {
                val partial = QuickParse.partialStore(input.text.toString())
                if (partial != chipFilter) {
                    chipFilter = partial
                    rebuildChips()
                } else preselectStore()
                updatePreview()
                paintHighlight(s)
            }
            override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
        })
        input.setOnEditorActionListener { _, actionId, event ->
            if (actionId == EditorInfo.IME_ACTION_DONE ||
                (event?.keyCode == KeyEvent.KEYCODE_ENTER && event.action == KeyEvent.ACTION_DOWN)
            ) {
                add()
                true
            } else false
        }
        findViewById<android.view.View>(R.id.add_button).setOnClickListener { add() }
        chips.setOnCheckedStateChangeListener { _, _ -> if (!settingChip) chipTouched = true }

        loadCache(requestedListId(intent))
        input.requestFocus()
        input.post {
            getSystemService(InputMethodManager::class.java)
                ?.showSoftInput(input, InputMethodManager.SHOW_IMPLICIT)
        }

        // Non-blocking refresh; keep the list the user may already have picked.
        Refresher.refresh(this) { ok ->
            if (ok && !isFinishing && !isDestroyed) loadCache(selected?.id)
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (!::spinner.isInitialized) return
        requestedListId(intent)?.let { id -> lists.indexOfFirst { it.id == id }.takeIf { it >= 0 }?.let { spinner.setSelection(it) } }
        if (intent.action == Intent.ACTION_SEND) {
            intent.getStringExtra(Intent.EXTRA_TEXT)?.let {
                input.setText(it.trim().replace(Regex("\\s*\\n\\s*"), " "))
                input.setSelection(input.text.length)
            }
        }
    }

    private fun requestedListId(i: Intent?): String? = i?.getStringExtra(EXTRA_LIST_ID)

    /** (Re)fills the list selector and store chips from the cache. */
    private fun loadCache(preferId: String?) {
        lists = prefs.lists
        stores = prefs.stores
        val wanted = lists.firstOrNull { it.id == preferId } ?: prefs.resolveDefaultList()
        spinner.adapter = ListAdapter()
        spinner.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(p: AdapterView<*>?, v: android.view.View?, pos: Int, id: Long) {
                selected = lists.getOrNull(pos)
                fitPill(selected?.name)
                applyTint()
                rebuildChips()
                updatePreview()
                paintHighlight(input.text)
            }

            override fun onNothingSelected(p: AdapterView<*>?) {}
        }
        val idx = lists.indexOfFirst { it.id == wanted?.id }
        if (idx >= 0) spinner.setSelection(idx)
        selected = lists.getOrNull(if (idx >= 0) idx else 0)
        fitPill(selected?.name)
        applyTint()
        rebuildChips()
    }

    /**
     * Sets the pill width from the measured name. Spinner's own wrap_content
     * measuring ignored the row's width and clipped the name.
     */
    private fun fitPill(name: String?) {
        val d = resources.displayMetrics
        val tv = layoutInflater.inflate(R.layout.item_list, null, false) as TextView
        tv.text = name ?: ""
        tv.measure(View.MeasureSpec.UNSPECIFIED, View.MeasureSpec.UNSPECIFIED)
        // row (text + its padding) + dot 10dp + gap 8dp + spinner padding + slack 8dp
        val extra = (10 + 8 + 8) * d.density + spinner.paddingLeft + spinner.paddingRight
        val w = (tv.measuredWidth + extra).toInt().coerceAtMost((d.widthPixels * 0.8f).toInt())
        spinner.layoutParams = spinner.layoutParams.apply { width = w }
    }

    private val listColorIds = intArrayOf(
        R.color.list_0, R.color.list_1, R.color.list_2, R.color.list_3,
        R.color.list_4, R.color.list_5, R.color.list_6, R.color.list_7
    )

    private fun colorOf(l: TodoList?): Int =
        ContextCompat.getColor(this, if (l == null) R.color.qa_accent else listColorIds[l.colorIndex])

    /** Send button and checked chips follow the selected list's colour, like the web app. */
    private fun applyTint() {
        val c = colorOf(selected)
        findViewById<View>(R.id.add_button).backgroundTintList = ColorStateList.valueOf(c)
        findViewById<View>(R.id.field).background = fieldBackground(c)
    }

    private fun fieldBackground(accent: Int): StateListDrawable {
        val r = 999f * resources.displayMetrics.density
        fun shape(fill: Int, stroke: Int, w: Float) = GradientDrawable().apply {
            cornerRadius = r
            setColor(fill)
            setStroke((w * resources.displayMetrics.density).toInt().coerceAtLeast(1), stroke)
        }
        return StateListDrawable().apply {
            addState(intArrayOf(android.R.attr.state_focused),
                shape(ContextCompat.getColor(this@QuickAddActivity, R.color.qa_surface), accent, 1.5f))
            addState(intArrayOf(),
                shape(ContextCompat.getColor(this@QuickAddActivity, R.color.qa_field),
                    ContextCompat.getColor(this@QuickAddActivity, R.color.qa_line), 1f))
        }
    }

    /** List picker rows: coloured dot plus name. */
    private inner class ListAdapter : BaseAdapter() {
        override fun getCount() = lists.size
        override fun getItem(position: Int) = lists[position]
        override fun getItemId(position: Int) = position.toLong()

        private fun row(position: Int, convert: View?, parent: ViewGroup, compact: Boolean): View {
            val tv = (convert as? TextView)
                ?: layoutInflater.inflate(R.layout.item_list, parent, false) as TextView
            val l = lists[position]
            tv.text = l.name
            val dot = ContextCompat.getDrawable(this@QuickAddActivity, R.drawable.dot)!!.mutate()
            dot.setTint(colorOf(l))
            tv.setCompoundDrawablesRelativeWithIntrinsicBounds(dot, null, null, null)
            if (compact) {
                val d = resources.displayMetrics
                tv.minHeight = (36 * d.density).toInt()
                // Grow with the name; ellipsize only when it is wider than most of the sheet.
                tv.maxWidth = (d.widthPixels * 0.8f).toInt()
                tv.setPaddingRelative(tv.paddingStart, tv.paddingTop, (6 * d.density).toInt(), tv.paddingBottom)
            }
            return tv
        }

        override fun getView(position: Int, convertView: View?, parent: ViewGroup) =
            row(position, convertView, parent, true)

        override fun getDropDownView(position: Int, convertView: View?, parent: ViewGroup) =
            row(position, convertView, parent, false)
    }

    private fun rebuildChips() {
        val keep = selectedChipStores()
        settingChip = true
        chips.removeAllViews()
        val shopping = selected?.isShopping == true
        chipScroll.visibility = if (shopping && stores.isNotEmpty()) android.view.View.VISIBLE else android.view.View.GONE
        if (shopping) {
            for (s in QuickParse.filterStores(stores, chipFilter)) {
                val chip = layoutInflater.inflate(R.layout.chip_store, chips, false) as Chip
                chip.apply {
                    text = s
                    isCheckable = true
                    id = android.view.View.generateViewId()
                    isChecked = keep.any { it.equals(s, ignoreCase = true) }
                    setOnClickListener { onChipTapped(this, s) }
                    chipBackgroundColor = ColorStateList(
                        arrayOf(intArrayOf(android.R.attr.state_checked), intArrayOf()),
                        intArrayOf(colorOf(selected), ContextCompat.getColor(this@QuickAddActivity, R.color.qa_surface2))
                    )
                }
                chips.addView(chip)
            }
        }
        settingChip = false
        preselectStore()
    }

    /** With an unfinished `@word` in the text, a tapped chip completes it instead of staying checked. */
    private fun onChipTapped(chip: Chip, store: String) {
        val text = input.text.toString()
        if (QuickParse.partialStore(text) == null) return
        settingChip = true
        chip.isChecked = false
        settingChip = false
        input.setText(QuickParse.completeStore(text, store))
        input.setSelection(input.text.length)
    }

    private fun selectedChipStores(): List<String> {
        if (!::chips.isInitialized) return emptyList()
        return chips.checkedChipIds.mapNotNull { chips.findViewById<Chip>(it)?.text?.toString() }
    }

    private fun setChipStores(stores: List<String>) {
        settingChip = true
        chips.clearCheck()
        for (i in 0 until chips.childCount) {
            val c = chips.getChildAt(i) as Chip
            if (stores.any { c.text.toString().equals(it, ignoreCase = true) }) c.isChecked = true
        }
        settingChip = false
    }

    /** Pre-selects the store used last for the same text, unless the user picked a chip. */
    private fun preselectStore() {
        if (selected?.isShopping != true || chipTouched) return
        val parsed = QuickParse.parse(input.text.toString(), stores)
        val remembered = if (parsed != null && parsed.stores.isEmpty()) QuickParse.splitStores(prefs.lastStoreFor(parsed.text)) else emptyList()
        setChipStores(remembered)
    }

    /** Dates and repeats are read only for tasks lists, as in the web app. */
    private fun quickDates(): QuickDates? {
        if (selected?.kind != "tasks") return null
        return QuickDates.parse(input.text.toString().trim(), ZonedDateTime.now())
    }

    private class HlSpan(color: Int) : BackgroundColorSpan(color)

    /** Tints the recognised date and repeat phrases; only spans are touched, never the text. */
    private fun paintHighlight(e: Editable?) {
        e ?: return
        e.getSpans(0, e.length, HlSpan::class.java).forEach { e.removeSpan(it) }
        if (selected?.kind != "tasks") return
        val q = QuickDates.parse(e.toString(), ZonedDateTime.now()) ?: return
        val color = ContextCompat.getColor(this, R.color.qa_hl)
        for ((st, en) in listOfNotNull(q.date?.let { it.start to it.end }, q.repeatMatch?.let { it.start to it.end })) {
            if (st in 0 until en && en <= e.length) e.setSpan(HlSpan(color), st, en, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        }
    }

    private fun updatePreview() {
        val p = quickDates()?.preview(ZoneId.systemDefault())
        preview.text = p ?: ""
        preview.visibility = if (p.isNullOrEmpty()) View.GONE else View.VISIBLE
    }

    private fun add() {
        val list = selected
        if (list == null) {
            confirmation.text = "No lists yet. Open the app while online."
            return
        }
        val dates = quickDates()
        val parsed = QuickParse.parse(dates?.text ?: input.text.toString(), stores) ?: return
        val store = parsed.store ?: if (list.isShopping) QuickParse.joinStores(selectedChipStores()) else null
        val item = PendingItem(UUID.randomUUID().toString(), list.id, parsed.text, store, System.currentTimeMillis(),
            dates?.due, dates?.remindAt, dates?.repeat)

        // File write and job scheduling happen off the UI thread.
        val app = applicationContext
        Refresher.background {
            PendingQueue.get(app).add(item)
            SendWorker.enqueue(app)
        }
        prefs.rememberStore(parsed.text, store)

        confirmation.text = "Added: ${parsed.text}" + (store?.let { " ($it)" } ?: "")
        input.setText("")
        chipTouched = false
        setChipStores(emptyList())
        input.requestFocus()
    }

    companion object {
        const val EXTRA_LIST_ID = "list_id"

        fun intent(ctx: Context, listId: String?): Intent =
            Intent(ctx, QuickAddActivity::class.java).apply {
                if (listId != null) putExtra(EXTRA_LIST_ID, listId)
                // Distinct data so each list gets its own PendingIntent identity.
                data = android.net.Uri.parse("todoadd://add/${listId ?: "default"}")
            }
    }
}
