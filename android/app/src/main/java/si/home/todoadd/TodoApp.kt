package si.home.todoadd

import android.app.Application
import com.google.android.material.color.DynamicColors

class TodoApp : Application() {
    override fun onCreate() {
        super.onCreate()
        DynamicColors.applyToActivitiesIfAvailable(this)
    }
}
