package dev.jumi.voice.pocketruntime

/**
 * Pure-JVM thermal/battery pacing decision for Pocket Runtime heavy work.
 *
 * Mirrors the Python ThermalPacer rules: Android sends PowerManager thermal
 * status constants (0 NONE .. 6 SHUTDOWN) plus battery percent and charging.
 * The decision is visible to the user; heavy work pauses instead of silently
 * cooking the phone.
 */
object DeviceThermalProbe {
    const val THERMAL_NONE = 0
    const val THERMAL_LIGHT = 1
    const val THERMAL_MODERATE = 2
    const val THERMAL_SEVERE = 3
    const val THERMAL_CRITICAL = 4
    const val THERMAL_EMERGENCY = 5
    const val THERMAL_SHUTDOWN = 6

    data class PacingInput(
        val thermalStatus: Int,
        val batteryPercent: Int,
        val charging: Boolean,
        val valid: Boolean = true,
        // Optional memory pressure (ActivityManager.MemoryInfo): null = unknown.
        val memoryLow: Boolean? = null,
        val memoryAvailRatio: Double? = null,
    )

    data class Decision(
        val action: String,
        val delaySeconds: Double,
        val reason: String,
    )

    fun decide(input: PacingInput): Decision {
        if (!input.valid) return Decision("run", 0.0, "host_state_unknown")
        val thermal = input.thermalStatus.coerceIn(0, 6)
        val battery = input.batteryPercent.coerceIn(0, 100)
        val actions = mutableListOf<Decision>()
        when {
            thermal >= THERMAL_EMERGENCY -> actions.add(Decision("stop", 0.0, "thermal_emergency"))
            thermal == THERMAL_CRITICAL -> actions.add(Decision("pause", 0.0, "thermal_critical"))
            thermal == THERMAL_SEVERE -> actions.add(Decision("throttle", 2.0, "thermal_severe"))
            thermal == THERMAL_MODERATE -> {
                if (input.charging) {
                    actions.add(Decision("run", 0.0, "thermal_moderate_ok_charging"))
                } else {
                    actions.add(Decision("throttle", 0.5, "thermal_moderate"))
                }
            }
            thermal == THERMAL_LIGHT -> actions.add(Decision("run", 0.0, "thermal_light"))
            else -> actions.add(Decision("run", 0.0, "thermal_normal"))
        }
        if (!input.charging && battery <= 10) {
            actions.add(Decision("pause", 0.0, "battery_low"))
        } else if (!input.charging && battery <= 20) {
            actions.add(Decision("throttle", 1.0, "battery_saver"))
        }
        val rank = mapOf("run" to 0, "throttle" to 1, "pause" to 2, "stop" to 3)
        return actions.maxByOrNull { rank[it.action] ?: 0 } ?: Decision("run", 0.0, "thermal_normal")
    }

    fun visible(input: PacingInput, decision: Decision): String {
        val thermal = input.thermalStatus.coerceIn(0, 6)
        val battery = input.batteryPercent.coerceIn(0, 100)
        val charging = if (input.charging) "yes" else "no"
        return "thermal=$thermal battery=$battery% charging=$charging -> ${decision.action} (${decision.reason})"
    }

    fun stateJson(input: PacingInput): String {
        val decision = decide(input)
        val thermal = input.thermalStatus.coerceIn(0, 6)
        val battery = input.batteryPercent.coerceIn(0, 100)
        // Unknown stays null (never 0) so Python records it as "unknown".
        val memoryLow = input.memoryLow?.toString() ?: "null"
        val memoryRatio = input.memoryAvailRatio
            ?.takeIf { it in 0.0..1.0 }
            ?.let { String.format(java.util.Locale.US, "%.4f", it) } ?: "null"
        return "{" +
            "\"thermal_status\":$thermal," +
            "\"battery_percent\":$battery," +
            "\"charging\":${input.charging}," +
            "\"memory_low\":$memoryLow," +
            "\"memory_avail_ratio\":$memoryRatio," +
            "\"action\":\"${decision.action}\"," +
            "\"reason\":\"${decision.reason}\"," +
            "\"visible\":\"${visible(input, decision)}\"" +
            "}"
    }
}
