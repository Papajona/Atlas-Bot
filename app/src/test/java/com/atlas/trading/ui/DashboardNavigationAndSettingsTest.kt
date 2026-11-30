package com.atlas.trading.ui

import org.junit.Assert.*
import org.junit.Test

class DashboardNavigationAndSettingsTest {

    @Test
    fun testDashboardTabEnumCoverage() {
        val tabs = DashboardTab.values()
        assertEquals(4, tabs.size)
        assertTrue(tabs.contains(DashboardTab.HOME))
        assertTrue(tabs.contains(DashboardTab.PORTFOLIO))
        assertTrue(tabs.contains(DashboardTab.MARKET))
        assertTrue(tabs.contains(DashboardTab.SETTINGS))
    }

    @Test
    fun testAssetClassCoverage() {
        val classes = AssetClass.values()
        assertTrue(classes.size >= 4)
        assertEquals("All Markets", AssetClass.ALL.label)
        assertEquals("Crypto", AssetClass.CRYPTO.label)
        assertEquals("Forex", AssetClass.FOREX.label)
        assertEquals("Commodities", AssetClass.COMMODITIES.label)
        assertEquals("all", AssetClass.ALL.scannerAssetClass)
        assertEquals("crypto", AssetClass.CRYPTO.scannerAssetClass)
        assertEquals("forex", AssetClass.FOREX.scannerAssetClass)
        assertEquals("commodity", AssetClass.COMMODITIES.scannerAssetClass)
    }

    @Test
    fun staleChartPreferenceLoadCannotOverwriteANewerLocalEdit() {
        assertTrue(shouldApplyLoadedChartPreferences(4, 4))
        assertFalse(shouldApplyLoadedChartPreferences(4, 5))
    }

    @Test
    fun equityHistoryParserAcceptsPythonUtcOffsets() {
        val utcOffset = parseEquityObservationEpochMillis("2026-11-30T09:00:00+00:00")
        val zSuffix = parseEquityObservationEpochMillis("2026-11-30T09:00:00Z")
        val positiveOffset = parseEquityObservationEpochMillis("2026-11-30T14:30:00+05:30")

        assertEquals(java.time.Instant.parse("2026-11-30T09:00:00Z").toEpochMilli(), utcOffset)
        assertEquals(utcOffset, zSuffix)
        assertEquals(utcOffset, positiveOffset)
        assertNull(parseEquityObservationEpochMillis("not-a-timestamp"))
    }

    @Test
    fun chartSelectionStaysWithinCurrentPointRange() {
        assertEquals(0, safeEquityChartSelectedIndex(-1, 3))
        assertEquals(2, safeEquityChartSelectedIndex(8, 3))
        assertEquals(2, safeEquityChartSelectedIndex(null, 3))
        assertNull(safeEquityChartSelectedIndex(0, 0))
    }

    @Test
    fun dashboardDoesNotFabricateHistoricalEquityData() {
        // Historical values must come from an authenticated customer API, never a generated demo curve.
        assertTrue(generate30DayEquityData().isEmpty())
    }
}
