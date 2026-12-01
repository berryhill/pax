package uk.co.mrsheep.halive.ui.skills

import uk.co.mrsheep.halive.core.Profile
import uk.co.mrsheep.halive.services.bridge.BridgeSkillSummary

/**
 * Pure Kotlin formatting and classification helpers for the Skills Inspector
 * and Profile Editor skill pinning UI (#17).
 */
object SkillsUiFormatter {

    fun activationStateLabel(skill: BridgeSkillSummary, profile: Profile?): String {
        if (profile != null) {
            if (skill.name in profile.disabledSkills) return "Disabled"
            if (skill.name in profile.pinnedSkills) return "Pinned"
        }
        return if (skill.defaultActive) "Default" else "On-Demand"
    }

    fun localityBadge(locality: String): String = when (locality.trim().lowercase()) {
        "on-device" -> "ON-DEVICE"
        "local-bridge" -> "LOCAL-BRIDGE"
        "remote-fleet" -> "REMOTE-FLEET"
        else -> locality.uppercase().ifBlank { "LOCAL-BRIDGE" }
    }

    fun dependencyHealthLabel(skill: BridgeSkillSummary): String {
        if (skill.ready) return "Ready"
        val missing = buildList {
            if (skill.missingLocalTools.isNotEmpty()) {
                add("local tools: ${skill.missingLocalTools.joinToString(", ")}")
            }
            if (skill.missingMcp.isNotEmpty()) {
                add("MCP: ${skill.missingMcp.joinToString(", ")}")
            }
        }
        return if (missing.isEmpty()) "Degraded" else "Missing ${missing.joinToString("; ")}"
    }

    fun filterSkills(
        skills: List<BridgeSkillSummary>,
        query: String = "",
        localityFilter: String? = null
    ): List<BridgeSkillSummary> {
        val needle = query.trim().lowercase()
        val loc = localityFilter?.trim()?.lowercase()?.takeIf { it.isNotBlank() && it != "all" }
        return skills.filter { skill ->
            val matchesLoc = loc == null || skill.locality.lowercase() == loc
            if (!matchesLoc) return@filter false
            if (needle.isEmpty()) return@filter true
            skill.name.lowercase().contains(needle) ||
                skill.description.lowercase().contains(needle) ||
                skill.category.lowercase().contains(needle) ||
                skill.tags.any { it.lowercase().contains(needle) }
        }
    }
}
