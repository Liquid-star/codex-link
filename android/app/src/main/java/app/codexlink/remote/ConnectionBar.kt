package app.codexlink.remote

import android.content.Context
import android.text.TextUtils
import android.view.Gravity
import android.view.accessibility.AccessibilityNodeInfo
import android.widget.LinearLayout
import android.widget.TextView

internal class ConnectionBar(
    context: Context,
    openSettings: () -> Unit,
) : LinearLayout(context) {
    private fun dp(value: Int) = (value * resources.displayMetrics.density + 0.5f).toInt()

    val status = TextView(context).apply {
        textSize = 12f
        setTextColor(0xff25322b.toInt())
        setSingleLine()
        ellipsize = TextUtils.TruncateAt.END
        gravity = Gravity.CENTER_VERTICAL
        id = R.id.connection_status
    }
    private val gear = TextView(context).apply {
        text = "⚙"
        setTextSize(android.util.TypedValue.COMPLEX_UNIT_DIP, 23f)
        gravity = Gravity.CENTER
        setTextColor(0xff3f5346.toInt())
        contentDescription = "连接设置"
        isClickable = true
        isFocusable = true
        val background = android.util.TypedValue()
        context.theme.resolveAttribute(android.R.attr.selectableItemBackgroundBorderless, background, true)
        setBackgroundResource(background.resourceId)
        setOnClickListener { openSettings() }
        id = R.id.connection_settings
    }
    private var connection = "Codex Link"

    init {
        orientation = HORIZONTAL
        gravity = Gravity.CENTER_VERTICAL
        setPadding(dp(14), 0, dp(8), 0)
        status.text = connection
        addView(status, LayoutParams(0, dp(48), 1f))
        addView(gear, LayoutParams(dp(48), dp(48)))
    }

    fun message(value: String) {
        if (connection == value) return
        connection = value
        status.contentDescription = value
        status.text = value
    }
}
