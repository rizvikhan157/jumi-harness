package dev.jumi.voice.shell

import android.app.Activity
import android.content.Context
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.InsetDrawable
import android.provider.Settings
import android.view.Gravity
import android.view.ViewGroup
import android.view.animation.DecelerateInterpolator
import android.widget.LinearLayout
import android.widget.TextView
import androidx.core.content.ContextCompat
import dev.jumi.voice.R

/**
 * Coworker | Codes segmented pill: a grey track with a darker selected
 * pill, built from plain framework views (pattern-only Jumi code, no
 * library code copied).
 *
 * Polish that comes with it: 48dp touch targets on every segment,
 * screen-reader state descriptions, a 180ms selection scale transition
 * that is skipped when the system animator scale is off (reduced
 * motion), and the last choice remembered per device.
 */
class JumiModeBarView(
    private val activity: Activity,
    initial: JumiMode,
    private val onSelect: (JumiMode) -> Unit,
) {
    private val density = activity.resources.displayMetrics.density
    private val transitionMs = JumiShell.transitionMs(reducedMotion(activity))
    private val segments = LinkedHashMap<JumiMode, TextView>()
    private var current: JumiMode = initial

    val root: LinearLayout = LinearLayout(activity).apply {
        orientation = LinearLayout.HORIZONTAL
        gravity = Gravity.CENTER
        minimumHeight = dp(JumiShell.TOUCH_TARGET_DP)
        background = GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dp(JumiShell.PILL_RADIUS_DP).toFloat()
            setColor(ContextCompat.getColor(activity, R.color.jumi_mode_track))
        }
        setPadding(
            dp(JumiShell.SELECTED_INSET_DP), 0,
            dp(JumiShell.SELECTED_INSET_DP), 0,
        )
    }

    init {
        for (mode in JumiMode.ORDERED) {
            val segment = TextView(activity).apply {
                text = mode.label
                textSize = 13f
                gravity = Gravity.CENTER
                maxLines = 1
                includeFontPadding = false
                minimumWidth = dp(JumiShell.TOUCH_TARGET_DP)
                minHeight = dp(JumiShell.TOUCH_TARGET_DP)
                setPadding(dp(14), 0, dp(14), 0)
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                    LinearLayout.LayoutParams.MATCH_PARENT,
                )
                isClickable = true
                isFocusable = true
                stateListAnimator = null
                setOnClickListener { choose(mode) }
            }
            segments[mode] = segment
            root.addView(segment)
        }
        paint(animate = false)
    }

    /** Show [mode] as selected without firing the callback (state sync). */
    fun show(mode: JumiMode) {
        if (mode == current) return
        current = mode
        paint(animate = false)
    }

    fun selected(): JumiMode = current

    private fun choose(mode: JumiMode) {
        if (!JumiShell.changesMode(current, mode)) return
        current = mode
        remember(activity, mode)
        paint(animate = true)
        onSelect(mode)
    }

    private fun selectedBackground(): InsetDrawable {
        val inset = dp(JumiShell.SELECTED_INSET_DP)
        return InsetDrawable(
            GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = dp(JumiShell.SELECTED_RADIUS_DP).toFloat()
                setColor(ContextCompat.getColor(activity, R.color.jumi_mode_selected))
            },
            inset, inset, inset, inset,
        )
    }

    private fun paint(animate: Boolean) {
        for ((mode, view) in segments) {
            val on = mode == current
            view.isSelected = on
            view.contentDescription = JumiShell.segmentDescription(mode, on)
            view.setTextColor(
                ContextCompat.getColor(
                    activity,
                    if (on) R.color.jumi_text else R.color.jumi_text_secondary,
                )
            )
            view.background = if (on) selectedBackground() else null
            view.paint.isFakeBoldText = on
            view.alpha = if (on) 1f else 0.86f
            view.animate().cancel()
            if (animate && on && transitionMs > 0L) {
                view.scaleX = 0.94f
                view.scaleY = 0.94f
                view.animate()
                    .scaleX(1f)
                    .scaleY(1f)
                    .setDuration(transitionMs)
                    .setInterpolator(DecelerateInterpolator())
                    .start()
            } else {
                view.scaleX = 1f
                view.scaleY = 1f
            }
        }
    }

    private fun dp(value: Int): Int = (value * density + 0.5f).toInt()

    companion object {
        fun savedMode(context: Context): JumiMode = JumiShell.savedMode(
            context.getSharedPreferences(JumiShell.PREFS_NAME, Context.MODE_PRIVATE)
                .getString(JumiShell.KEY_MODE, null)
        )

        fun remember(context: Context, mode: JumiMode) {
            context.getSharedPreferences(JumiShell.PREFS_NAME, Context.MODE_PRIVATE)
                .edit()
                .putString(JumiShell.KEY_MODE, JumiShell.rememberedValue(mode))
                .apply()
        }

        fun reducedMotion(context: Context): Boolean = try {
            Settings.Global.getFloat(
                context.contentResolver,
                Settings.Global.ANIMATOR_DURATION_SCALE,
                1f,
            ) == 0f
        } catch (_: Throwable) {
            false
        }

        /**
         * Centre the pill in a top-bar slot (used by the Codes screen,
         * which has no existing menu or trust button to place beside it).
         */
        fun installSlot(
            activity: Activity,
            slot: ViewGroup?,
            initial: JumiMode,
            onSelect: (JumiMode) -> Unit,
        ): JumiModeBarView {
            val bar = JumiModeBarView(activity, initial, onSelect)
            slot?.let { container ->
                container.removeAllViews()
                val density = activity.resources.displayMetrics.density
                val wrap = LinearLayout(activity).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER
                    setPadding(
                        0,
                        (6 * density + 0.5f).toInt(),
                        0,
                        (3 * density + 0.5f).toInt(),
                    )
                }
                wrap.addView(bar.root)
                container.addView(wrap)
            }
            return bar
        }
    }
}
