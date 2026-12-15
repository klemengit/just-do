package si.home.todoadd

import android.app.PendingIntent
import android.appwidget.AppWidgetManager
import android.appwidget.AppWidgetProvider
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.widget.RemoteViews
import androidx.core.content.ContextCompat

class AddWidgetProvider : AppWidgetProvider() {

    override fun onUpdate(ctx: Context, mgr: AppWidgetManager, ids: IntArray) {
        val prefs = Prefs(ctx)
        ids.forEach { mgr.updateAppWidget(it, build(ctx, prefs, it)) }
    }

    override fun onDeleted(ctx: Context, ids: IntArray) {
        val prefs = Prefs(ctx)
        ids.forEach { prefs.removeWidget(it) }
    }

    companion object {
        private val listColorIds = intArrayOf(
            R.color.list_0, R.color.list_1, R.color.list_2, R.color.list_3,
            R.color.list_4, R.color.list_5, R.color.list_6, R.color.list_7
        )

        fun build(ctx: Context, prefs: Prefs, widgetId: Int): RemoteViews {
            val listId = prefs.widgetList(widgetId)
            val list = prefs.lists.firstOrNull { it.id == listId }
            val views = RemoteViews(ctx.packageName, R.layout.widget)
            views.setTextViewText(R.id.widget_name, list?.name ?: "Add")
            val colorRes = if (list == null) R.color.qa_accent else listColorIds[list.colorIndex]
            views.setInt(R.id.widget_tile, "setColorFilter", ContextCompat.getColor(ctx, colorRes))
            val intent = QuickAddActivity.intent(ctx, listId)
            val pi = PendingIntent.getActivity(
                ctx, widgetId, intent,
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
            )
            views.setOnClickPendingIntent(R.id.widget_root, pi)
            views.setOnClickPendingIntent(R.id.widget_button, pi)
            return views
        }

        fun update(ctx: Context, widgetId: Int) {
            val mgr = AppWidgetManager.getInstance(ctx)
            mgr.updateAppWidget(widgetId, build(ctx, Prefs(ctx), widgetId))
        }

        fun updateAll(ctx: Context) {
            val mgr = AppWidgetManager.getInstance(ctx)
            val ids = mgr.getAppWidgetIds(ComponentName(ctx, AddWidgetProvider::class.java))
            val prefs = Prefs(ctx)
            ids.forEach { mgr.updateAppWidget(it, build(ctx, prefs, it)) }
        }
    }
}
