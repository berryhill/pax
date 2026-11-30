package uk.co.mrsheep.halive.core

import android.content.Context

/**
 * Legacy compatibility facade delegating to FleetConfig.
 */
object HAConfig {

    fun isConfigured(context: Context): Boolean = FleetConfig.isConfigured(context)

    fun getHaUrl(context: Context): String? = FleetConfig.getBaseUrl(context)

    fun clearConfig(context: Context) = FleetConfig.clearConfig(context)

    fun isValidUrl(url: String): Boolean = FleetConfig.isValidUrl(url)
}
