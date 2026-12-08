package app.codexlink.remote

import android.app.Activity
import android.app.AlertDialog
import android.text.InputFilter
import android.text.InputType
import android.text.TextUtils
import android.view.View
import android.view.WindowManager
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView

internal fun Activity.promptBackupPassphrase(creating: Boolean = true, onSubmit: (CharArray) -> Unit) {
    val padding = (24 * resources.displayMetrics.density).toInt()
    val fields = LinearLayout(this).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(padding, 0, padding, 0)
    }
    fun field(label: String) = EditText(this).apply {
        hint = label
        inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        setSingleLine(true)
        filters = arrayOf(InputFilter.LengthFilter(ProfileBackup.MAX_PASSPHRASE))
        importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO
        isSaveEnabled = false
    }
    val password = field(if (creating) "备份口令（至少 ${ProfileBackup.MIN_PASSPHRASE} 个字符）" else "备份口令")
    val confirm = if (creating) field("再次输入备份口令") else null
    fields.addView(TextView(this).apply {
        text = if (creating) "备份包含主机、线路和已记住的 SSH 凭据。请设置单独的备份口令，导入时会用到。"
        else "输入导出配置时设置的备份口令。"
    })
    fields.addView(password)
    if (confirm != null) fields.addView(confirm)
    val contents = ScrollView(this).apply { addView(fields) }
    val dialog = AlertDialog.Builder(this).setTitle(if (creating) "导出配置" else "解锁配置").setView(contents)
        .setNegativeButton("取消", null).setPositiveButton(if (creating) "选择保存位置" else "解锁", null).create()
    dialog.window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
    dialog.setOnDismissListener {
        password.text.clear()
        confirm?.text?.clear()
    }
    dialog.show()
    dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
        if (password.length() < ProfileBackup.MIN_PASSPHRASE) {
            password.error = "至少输入 ${ProfileBackup.MIN_PASSPHRASE} 个字符"
            return@setOnClickListener
        }
        if (confirm != null && !TextUtils.equals(password.text, confirm.text)) {
            confirm.error = "两次输入的口令不同"
            return@setOnClickListener
        }
        val passphrase = CharArray(password.length()) { password.text[it] }
        dialog.dismiss()
        onSubmit(passphrase)
    }
}
