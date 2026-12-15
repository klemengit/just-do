package si.home.todoadd

import android.app.PendingIntent
import android.content.Intent
import android.os.Build
import android.service.quicksettings.Tile
import android.service.quicksettings.TileService

class AddTileService : TileService() {

    override fun onStartListening() {
        val tile = qsTile ?: return
        val list = Prefs(this).resolveDefaultList()
        tile.label = if (list != null) "+ ${list.name}" else "Todo add"
        tile.state = Tile.STATE_INACTIVE
        tile.updateTile()
    }

    override fun onClick() {
        val list = Prefs(this).resolveDefaultList()
        val intent = QuickAddActivity.intent(this, list?.id).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        if (Build.VERSION.SDK_INT >= 34) {
            val pi = PendingIntent.getActivity(
                this, 0, intent, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
            )
            startActivityAndCollapse(pi)
        } else {
            @Suppress("DEPRECATION")
            startActivityAndCollapse(intent)
        }
    }
}
