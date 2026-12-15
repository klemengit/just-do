package si.home.todoadd

import android.appwidget.AppWidgetManager
import android.content.Intent
import android.os.Bundle
import android.widget.ArrayAdapter
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity

/** Lets the user pick the list for a widget when placing it. */
class WidgetConfigActivity : AppCompatActivity() {
    private var widgetId = AppWidgetManager.INVALID_APPWIDGET_ID
    private lateinit var listView: ListView
    private lateinit var message: TextView
    private var shown: List<TodoList> = emptyList()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setResult(RESULT_CANCELED)
        widgetId = intent.getIntExtra(
            AppWidgetManager.EXTRA_APPWIDGET_ID, AppWidgetManager.INVALID_APPWIDGET_ID
        )
        if (widgetId == AppWidgetManager.INVALID_APPWIDGET_ID) {
            finish()
            return
        }
        val pad = (16 * resources.displayMetrics.density).toInt()
        message = TextView(this).apply { setPadding(pad, pad, pad, pad) }
        listView = ListView(this)
        setContentView(LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            addView(TextView(context).apply {
                text = "Widget list"
                textSize = 18f
                setPadding(pad, pad, pad, 0)
            })
            addView(message)
            addView(listView)
        })
        listView.setOnItemClickListener { _, _, pos, _ -> choose(shown[pos]) }
        render()
        Refresher.refresh(this) { ok -> if (ok) render() }
    }

    private fun render() {
        val prefs = Prefs(this)
        shown = prefs.lists
        message.text = when {
            !prefs.loggedIn -> "Log in in the Todo add app first, then add the widget again."
            shown.isEmpty() -> "No lists yet. Loading..."
            else -> "Pick the list this widget adds to:"
        }
        listView.adapter = ArrayAdapter(
            this, android.R.layout.simple_list_item_1, shown.map { it.name }
        )
    }

    private fun choose(list: TodoList) {
        Prefs(this).setWidgetList(widgetId, list.id)
        AddWidgetProvider.update(this, widgetId)
        setResult(RESULT_OK, Intent().putExtra(AppWidgetManager.EXTRA_APPWIDGET_ID, widgetId))
        finish()
    }
}
