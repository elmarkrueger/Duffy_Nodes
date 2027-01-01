<template>
  <div class="gfp-root">
    <!-- Sub-Navigation: .cube LUTs vs Finishing Filters -->
    <div class="gfp-subtabs">
      <button
        type="button"
        class="gfp-subtab-btn"
        :class="{ active: subTab === 'luts' }"
        @click="subTab = 'luts'"
      >
        <span>.cube LUTs</span>
        <span v-if="lut.enabled && lut.path && lut.strength > 0.001" class="gfp-active-dot" />
      </button>
      <button
        type="button"
        class="gfp-subtab-btn"
        :class="{ active: subTab === 'filters' }"
        @click="subTab = 'filters'"
      >
        <span>Finishing Filters</span>
        <span v-if="hasActiveFilters" class="gfp-active-dot" />
      </button>
    </div>

    <!-- SUB-TAB 1: .CUBE LUTS -->
    <template v-if="subTab === 'luts'">
    <!-- Active .cube LUT Controls -->
    <div class="gfp-card">
      <div class="gfp-row-between">
        <span class="gfp-title">3D / 1D .cube LUT</span>
        <div class="gfp-inline-actions">
          <label class="gfp-switch-label" title="Toggle LUT on/off without losing selection">
            <input
              type="checkbox"
              :checked="lut.enabled"
              :disabled="!lut.path"
              @change="onToggleEnabled(($event.target as HTMLInputElement).checked)"
            />
            <span>{{ lut.enabled && lut.path ? "Active" : "Bypassed" }}</span>
          </label>
          <button
            type="button"
            class="gfp-btn gfp-btn-sm"
            :disabled="!lut.path"
            title="Clear active LUT"
            @click="clearLut"
          >
            Clear
          </button>
        </div>
      </div>

      <!-- Active LUT Status Banner -->
      <div class="gfp-active-box" :class="{ 'gfp-active-on': lut.enabled && !!lut.path }">
        <template v-if="lut.path">
          <div class="gfp-active-name" :title="lut.path">{{ activeDisplayName }}</div>
          <div class="gfp-active-meta">
            <span v-if="activeCategoryLabel" class="gfp-meta-cat">{{ activeCategoryLabel }}</span>
            <span v-if="loading" class="gfp-chip gfp-chip-loading">Loading…</span>
            <span v-else-if="loadedMeta" class="gfp-chip">
              {{ loadedMeta.lutType === 3 ? `3D ${loadedMeta.size}³` : `1D ${loadedMeta.size}` }}
            </span>
          </div>
        </template>
        <div v-else class="gfp-active-empty">
          No LUT selected — pick a <code>.cube</code> file from the library below.
        </div>
      </div>

      <div v-if="errorMessage" class="gfp-warning">
        {{ errorMessage }}
      </div>

      <!-- LUT Strength Slider -->
      <div class="gfp-control">
        <div class="gfp-slider-head">
          <span class="gfp-slider-label">LUT Intensity</span>
          <span class="gfp-slider-val">{{ Math.round(lut.strength * 100) }}%</span>
        </div>
        <input
          type="range"
          min="0"
          max="1"
          step="0.01"
          :value="lut.strength"
          class="gfp-range"
          @input="onStrengthInput(($event.target as HTMLInputElement).value)"
          @dblclick="onStrengthInput('1')"
        />
      </div>

      <!-- Pipeline Placement Toggle -->
      <div class="gfp-control">
        <div class="gfp-slider-head">
          <span class="gfp-slider-label">Pipeline Position</span>
          <span class="gfp-slider-hint">
            {{ lut.placement === "post" ? "After Primary Grade" : "Before Primary Grade" }}
          </span>
        </div>
        <div class="gfp-segmented">
          <button
            type="button"
            class="gfp-seg-btn"
            :class="{ active: lut.placement === 'post' }"
            title="Apply LUT after White Balance, Exposure, Curves, and Gradient Map (standard finishing)"
            @click="onPlacementChange('post')"
          >
            Post-Grade
          </button>
          <button
            type="button"
            class="gfp-seg-btn"
            :class="{ active: lut.placement === 'pre' }"
            title="Apply LUT first so White Balance, Exposure, and Curves shape the image after the LUT"
            @click="onPlacementChange('pre')"
          >
            Pre-Grade
          </button>
        </div>
      </div>
    </div>

    <!-- Dynamic .cube Library Browser -->
    <div class="gfp-card gfp-browser-card">
      <div class="gfp-row-between">
        <span class="gfp-title">
          LUT Library
          <span class="gfp-count-pill">{{ catalogCount }}</span>
        </span>
        <div class="gfp-inline-actions">
          <button
            type="button"
            class="gfp-btn gfp-btn-sm"
            :class="{ 'gfp-btn-fav-active': favoritesOnly }"
            :title="favoritesOnly ? 'Show all LUTs' : 'Show starred favorites only'"
            @click="favoritesOnly = !favoritesOnly"
          >
            &#x2605; {{ favoriteCount }}
          </button>
          <button
            type="button"
            class="gfp-btn gfp-btn-sm"
            :disabled="catalogLoading"
            title="Rescan D:\Duffy_Nodes\luts for newly added .cube files"
            @click="refreshCatalog"
          >
            {{ catalogLoading ? "…" : "↻ Refresh" }}
          </button>
        </div>
      </div>

      <!-- Category Filter -->
      <select v-model="selectedCategory" class="gfp-select">
        <option value="__all__">All Categories ({{ catalogItems.length }})</option>
        <option v-if="rootFileCount > 0" value="">Root Folder ({{ rootFileCount }})</option>
        <option v-for="cat in categoryOptions" :key="cat.key" :value="cat.key">
          {{ cat.label }} ({{ cat.count }})
        </option>
      </select>

      <!-- Search + Prev/Next Stepper -->
      <div class="gfp-search-row">
        <div class="gfp-search-wrap">
          <input
            v-model="searchQuery"
            type="text"
            class="gfp-search-input"
            placeholder="Search LUTs (e.g. Fuji, Kodak, Mono)…"
            @keydown.stop
          />
          <button
            v-if="searchQuery"
            type="button"
            class="gfp-search-clear"
            title="Clear search"
            @click="searchQuery = ''"
          >
            &times;
          </button>
        </div>

        <button
          type="button"
          class="gfp-btn gfp-btn-sm"
          :disabled="filteredItems.length === 0"
          title="Previous LUT in list (↑)"
          @click="stepSelection(-1)"
        >
          &#x25C0;
        </button>
        <button
          type="button"
          class="gfp-btn gfp-btn-sm"
          :disabled="filteredItems.length === 0"
          title="Next LUT in list (↓)"
          @click="stepSelection(1)"
        >
          &#x25B6;
        </button>
      </div>

      <div class="gfp-list-meta">
        <span>Showing {{ filteredItems.length }} of {{ catalogItems.length }}</span>
        <span v-if="activeFilteredIndex >= 0">
          #{{ activeFilteredIndex + 1 }} / {{ filteredItems.length }}
        </span>
      </div>

      <!-- Scrollable LUT List (Keyboard ↑/↓ live auditioning) -->
      <div v-if="catalogError" class="gfp-warning">
        {{ catalogError }}
      </div>
      <div
        v-else-if="!catalogLoading && !lutsDirExists"
        class="gfp-empty"
      >
        No <code>luts/</code> folder found in the Duffy_Nodes directory. Add <code>.cube</code> files and click Refresh.
      </div>
      <div
        v-else-if="!catalogLoading && filteredItems.length === 0"
        class="gfp-empty"
      >
        {{ favoritesOnly ? "No starred favorites match the current filter." : "No .cube LUTs match your search." }}
      </div>
      <div
        v-else
        ref="listRef"
        class="gfp-lut-list"
        tabindex="0"
        @keydown="onListKeyDown"
      >
        <div
          v-for="item in filteredItems"
          :key="item.id"
          :data-lut-id="item.id"
          class="gfp-lut-item"
          :class="{ selected: item.id === lut.path }"
          @click="selectLut(item)"
        >
          <button
            type="button"
            class="gfp-star-btn"
            :class="{ starred: favorites.has(item.id) }"
            :title="favorites.has(item.id) ? 'Remove from favorites' : 'Add to favorites'"
            @click.stop="toggleFavorite(item.id)"
          >
            {{ favorites.has(item.id) ? "★" : "☆" }}
          </button>
          <div class="gfp-lut-text">
            <div class="gfp-lut-name">{{ item.name }}</div>
            <div v-if="selectedCategory === '__all__' && item.category" class="gfp-lut-cat">
              {{ item.category.replace(/\//g, " / ") }}
            </div>
          </div>
        </div>
      </div>

      <div class="gfp-hint">
        Click any LUT or focus the list and use ↑ / ↓ arrows for instant live preview.
      </div>
    </div>
    </template>

    <!-- SUB-TAB 2: HIGH-PARITY FINISHING FILTERS -->
    <template v-else>
      <!-- Master Filter Rack Header -->
      <div class="gfp-card">
        <div class="gfp-row-between">
          <span class="gfp-title">Finishing Filter Rack</span>
          <div class="gfp-inline-actions">
            <label class="gfp-switch-label" title="Bypass or enable all finishing filters for A/B comparison">
              <input
                type="checkbox"
                :checked="filters.enabled"
                @change="updateFilters({ enabled: ($event.target as HTMLInputElement).checked })"
              />
              <span>{{ filters.enabled ? "Active" : "Bypassed" }}</span>
            </label>
            <button
              type="button"
              class="gfp-btn gfp-btn-sm"
              :disabled="!hasAnyFilterValue"
              title="Reset all finishing filters to neutral"
              @click="resetFilters"
            >
              Reset
            </button>
          </div>
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Master Filter Strength</span>
            <span class="gfp-slider-val">{{ Math.round(filters.master_strength * 100) }}%</span>
          </div>
          <input
            type="range"
            min="0"
            max="1"
            step="0.01"
            :value="filters.master_strength"
            class="gfp-range"
            @input="updateFilters({ master_strength: clampNum(($event.target as HTMLInputElement).value, 0, 1, 1) })"
            @dblclick="updateFilters({ master_strength: 1 })"
          />
        </div>
      </div>

      <!-- 1. Split-Toning -->
      <div class="gfp-card">
        <div class="gfp-row-between">
          <span class="gfp-title">Split-Toning</span>
          <span v-if="filters.split_toning.strength > 0.001" class="gfp-chip">
            {{ Math.round(filters.split_toning.strength * 100) }}%
          </span>
        </div>

        <div class="gfp-color-row">
          <label class="gfp-color-field">
            <span>Shadows</span>
            <div class="gfp-color-swatch-wrap">
              <input
                type="color"
                :value="filters.split_toning.shadow_color"
                class="gfp-color-input"
                @input="updateSplitToning({ shadow_color: ($event.target as HTMLInputElement).value })"
              />
              <span class="gfp-hex-val">{{ filters.split_toning.shadow_color }}</span>
            </div>
          </label>
          <label class="gfp-color-field">
            <span>Highlights</span>
            <div class="gfp-color-swatch-wrap">
              <input
                type="color"
                :value="filters.split_toning.highlight_color"
                class="gfp-color-input"
                @input="updateSplitToning({ highlight_color: ($event.target as HTMLInputElement).value })"
              />
              <span class="gfp-hex-val">{{ filters.split_toning.highlight_color }}</span>
            </div>
          </label>
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Strength</span>
            <span class="gfp-slider-val">{{ Math.round(filters.split_toning.strength * 100) }}%</span>
          </div>
          <input
            type="range"
            min="0"
            max="1"
            step="0.01"
            :value="filters.split_toning.strength"
            class="gfp-range"
            @input="updateSplitToning({ strength: clampNum(($event.target as HTMLInputElement).value, 0, 1, 0) })"
            @dblclick="updateSplitToning({ strength: 0 })"
          />
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Balance (Shadows / Highlights)</span>
            <span class="gfp-slider-val">{{ formatSigned(filters.split_toning.balance) }}</span>
          </div>
          <input
            type="range"
            min="-1"
            max="1"
            step="0.01"
            :value="filters.split_toning.balance"
            class="gfp-range"
            @input="updateSplitToning({ balance: clampNum(($event.target as HTMLInputElement).value, -1, 1, 0) })"
            @dblclick="updateSplitToning({ balance: 0 })"
          />
        </div>
      </div>

      <!-- 2. Film Finish (Vintage Fade & Bleach Bypass) -->
      <div class="gfp-card">
        <div class="gfp-title">Film Finish</div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Vintage Fade (Matte Blacks)</span>
            <span class="gfp-slider-val">{{ Math.round(filters.film_finish.vintage_fade * 100) }}%</span>
          </div>
          <input
            type="range"
            min="0"
            max="1"
            step="0.01"
            :value="filters.film_finish.vintage_fade"
            class="gfp-range"
            @input="updateFilmFinish({ vintage_fade: clampNum(($event.target as HTMLInputElement).value, 0, 1, 0) })"
            @dblclick="updateFilmFinish({ vintage_fade: 0 })"
          />
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Bleach Bypass (Silver Retention)</span>
            <span class="gfp-slider-val">{{ Math.round(filters.film_finish.bleach_bypass * 100) }}%</span>
          </div>
          <input
            type="range"
            min="0"
            max="1"
            step="0.01"
            :value="filters.film_finish.bleach_bypass"
            class="gfp-range"
            @input="updateFilmFinish({ bleach_bypass: clampNum(($event.target as HTMLInputElement).value, 0, 1, 0) })"
            @dblclick="updateFilmFinish({ bleach_bypass: 0 })"
          />
        </div>
      </div>

      <!-- 3. Film Halation (Resolution-Normalized) -->
      <div class="gfp-card">
        <div class="gfp-row-between">
          <span class="gfp-title">Film Halation</span>
          <span v-if="filters.halation.intensity > 0.001" class="gfp-chip">
            {{ filters.halation.intensity.toFixed(2) }}
          </span>
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Intensity</span>
            <span class="gfp-slider-val">{{ filters.halation.intensity.toFixed(2) }}</span>
          </div>
          <input
            type="range"
            min="0"
            max="1.5"
            step="0.01"
            :value="filters.halation.intensity"
            class="gfp-range"
            @input="updateHalation({ intensity: clampNum(($event.target as HTMLInputElement).value, 0, 1.5, 0) })"
            @dblclick="updateHalation({ intensity: 0 })"
          />
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Highlight Threshold</span>
            <span class="gfp-slider-val">{{ filters.halation.threshold.toFixed(2) }}</span>
          </div>
          <input
            type="range"
            min="0.5"
            max="1"
            step="0.01"
            :value="filters.halation.threshold"
            class="gfp-range"
            @input="updateHalation({ threshold: clampNum(($event.target as HTMLInputElement).value, 0.5, 1, 0.78) })"
            @dblclick="updateHalation({ threshold: 0.78 })"
          />
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Spread Radius (% Edge)</span>
            <span class="gfp-slider-val">{{ filters.halation.radius_pct.toFixed(2) }}%</span>
          </div>
          <input
            type="range"
            min="0.2"
            max="4"
            step="0.05"
            :value="filters.halation.radius_pct"
            class="gfp-range"
            @input="updateHalation({ radius_pct: clampNum(($event.target as HTMLInputElement).value, 0.2, 4, 1.2) })"
            @dblclick="updateHalation({ radius_pct: 1.2 })"
          />
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Emulsion Warmth (Amber / Crimson)</span>
            <span class="gfp-slider-val">{{ Math.round(filters.halation.warmth * 100) }}%</span>
          </div>
          <input
            type="range"
            min="0"
            max="1"
            step="0.01"
            :value="filters.halation.warmth"
            class="gfp-range"
            @input="updateHalation({ warmth: clampNum(($event.target as HTMLInputElement).value, 0, 1, 0.85) })"
            @dblclick="updateHalation({ warmth: 0.85 })"
          />
        </div>
      </div>

      <!-- 4. Optical Diffusion (Pro-Mist / Orton) -->
      <div class="gfp-card">
        <div class="gfp-row-between">
          <span class="gfp-title">Optical Diffusion</span>
          <span v-if="filters.diffusion.intensity > 0.001" class="gfp-chip">
            {{ filters.diffusion.mode === "orton" ? "Orton" : "Pro-Mist" }}
          </span>
        </div>

        <div class="gfp-segmented">
          <button
            type="button"
            class="gfp-seg-btn"
            :class="{ active: filters.diffusion.mode === 'pro_mist' }"
            title="Black Pro-Mist highlight bloom & soft contrast veil"
            @click="updateDiffusion({ mode: 'pro_mist' })"
          >
            Pro-Mist
          </button>
          <button
            type="button"
            class="gfp-seg-btn"
            :class="{ active: filters.diffusion.mode === 'orton' }"
            title="Dreamy Orton soft-focus glow with luminous contrast"
            @click="updateDiffusion({ mode: 'orton' })"
          >
            Orton Glow
          </button>
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Diffusion Intensity</span>
            <span class="gfp-slider-val">{{ Math.round(filters.diffusion.intensity * 100) }}%</span>
          </div>
          <input
            type="range"
            min="0"
            max="1"
            step="0.01"
            :value="filters.diffusion.intensity"
            class="gfp-range"
            @input="updateDiffusion({ intensity: clampNum(($event.target as HTMLInputElement).value, 0, 1, 0) })"
            @dblclick="updateDiffusion({ intensity: 0 })"
          />
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Softness Radius (% Edge)</span>
            <span class="gfp-slider-val">{{ filters.diffusion.radius_pct.toFixed(2) }}%</span>
          </div>
          <input
            type="range"
            min="0.3"
            max="5"
            step="0.05"
            :value="filters.diffusion.radius_pct"
            class="gfp-range"
            @input="updateDiffusion({ radius_pct: clampNum(($event.target as HTMLInputElement).value, 0.3, 5, 1.5) })"
            @dblclick="updateDiffusion({ radius_pct: 1.5 })"
          />
        </div>
      </div>

      <!-- 5. Detail & Local Contrast (Clarity & USM) -->
      <div class="gfp-card">
        <div class="gfp-title">Detail &amp; Local Contrast</div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Clarity (Midtone Local Contrast)</span>
            <span class="gfp-slider-val">{{ formatSigned(filters.detail.clarity) }}</span>
          </div>
          <input
            type="range"
            min="-1"
            max="1"
            step="0.01"
            :value="filters.detail.clarity"
            class="gfp-range"
            @input="updateDetail({ clarity: clampNum(($event.target as HTMLInputElement).value, -1, 1, 0) })"
            @dblclick="updateDetail({ clarity: 0 })"
          />
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Unsharp Mask Amount</span>
            <span class="gfp-slider-val">{{ filters.detail.usm_amount.toFixed(2) }}</span>
          </div>
          <input
            type="range"
            min="0"
            max="2"
            step="0.01"
            :value="filters.detail.usm_amount"
            class="gfp-range"
            @input="updateDetail({ usm_amount: clampNum(($event.target as HTMLInputElement).value, 0, 2, 0) })"
            @dblclick="updateDetail({ usm_amount: 0 })"
          />
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">USM Radius (% Edge)</span>
            <span class="gfp-slider-val">{{ filters.detail.usm_radius_pct.toFixed(2) }}%</span>
          </div>
          <input
            type="range"
            min="0.05"
            max="1"
            step="0.01"
            :value="filters.detail.usm_radius_pct"
            class="gfp-range"
            @input="updateDetail({ usm_radius_pct: clampNum(($event.target as HTMLInputElement).value, 0.05, 1, 0.25) })"
            @dblclick="updateDetail({ usm_radius_pct: 0.25 })"
          />
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">USM Edge Threshold</span>
            <span class="gfp-slider-val">{{ filters.detail.usm_threshold.toFixed(3) }}</span>
          </div>
          <input
            type="range"
            min="0"
            max="0.2"
            step="0.005"
            :value="filters.detail.usm_threshold"
            class="gfp-range"
            @input="updateDetail({ usm_threshold: clampNum(($event.target as HTMLInputElement).value, 0, 0.2, 0.02) })"
            @dblclick="updateDetail({ usm_threshold: 0.02 })"
          />
        </div>
      </div>
      <!-- 6. Surface / Bilateral Denoise (Edge-Preserving) -->
      <div class="gfp-card">
        <div class="gfp-row-between">
          <span class="gfp-title">Surface / Bilateral Denoise</span>
          <span v-if="filters.denoise.strength > 0.001" class="gfp-chip">
            {{ Math.round(filters.denoise.strength * 100) }}%
          </span>
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Denoise Strength</span>
            <span class="gfp-slider-val">{{ Math.round(filters.denoise.strength * 100) }}%</span>
          </div>
          <input
            type="range"
            min="0"
            max="1"
            step="0.01"
            :value="filters.denoise.strength"
            class="gfp-range"
            @input="updateDenoise({ strength: clampNum(($event.target as HTMLInputElement).value, 0, 1, 0) })"
            @dblclick="updateDenoise({ strength: 0 })"
          />
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Spatial Radius (% Edge)</span>
            <span class="gfp-slider-val">{{ filters.denoise.radius_pct.toFixed(2) }}%</span>
          </div>
          <input
            type="range"
            min="0.1"
            max="1.5"
            step="0.05"
            :value="filters.denoise.radius_pct"
            class="gfp-range"
            @input="updateDenoise({ radius_pct: clampNum(($event.target as HTMLInputElement).value, 0.1, 1.5, 0.45) })"
            @dblclick="updateDenoise({ radius_pct: 0.45 })"
          />
        </div>

        <div class="gfp-control">
          <div class="gfp-slider-head">
            <span class="gfp-slider-label">Edge Preservation Threshold</span>
            <span class="gfp-slider-val">{{ filters.denoise.edge_threshold.toFixed(2) }}</span>
          </div>
          <input
            type="range"
            min="0.02"
            max="0.5"
            step="0.01"
            :value="filters.denoise.edge_threshold"
            class="gfp-range"
            @input="updateDenoise({ edge_threshold: clampNum(($event.target as HTMLInputElement).value, 0.02, 0.5, 0.12) })"
            @dblclick="updateDenoise({ edge_threshold: 0.12 })"
          />
        </div>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from "vue";
import {
  clearClientLutCache,
  fetchLutCatalog,
  type LutCatalogItem,
} from "../utils/lutLoader";

export interface LutState {
  enabled: boolean;
  path: string;
  strength: number;
  placement: "post" | "pre";
}

export interface FiltersState {
  enabled: boolean;
  master_strength: number;
  split_toning: {
    shadow_color: string;
    highlight_color: string;
    balance: number;
    strength: number;
  };
  film_finish: {
    vintage_fade: number;
    bleach_bypass: number;
  };
  halation: {
    intensity: number;
    threshold: number;
    radius_pct: number;
    warmth: number;
  };
  diffusion: {
    intensity: number;
    radius_pct: number;
    mode: "pro_mist" | "orton";
  };
  detail: {
    clarity: number;
    usm_amount: number;
    usm_radius_pct: number;
    usm_threshold: number;
  };
  denoise: {
    strength: number;
    radius_pct: number;
    edge_threshold: number;
  };
}

export interface LoadedLutMeta {
  title: string;
  lutType: 1 | 3;
  size: number;
}

const FAVORITES_STORAGE_KEY = "duffy.rtg.favoriteLuts.v1";

const props = defineProps<{
  lut: LutState;
  filters: FiltersState;
  loadedMeta?: LoadedLutMeta | null;
  loading?: boolean;
  errorMessage?: string;
}>();

const emit = defineEmits<{
  (e: "update-lut", next: LutState): void;
  (e: "update-filters", next: FiltersState): void;
  (e: "catalog-refreshed"): void;
}>();

const subTab = ref<"luts" | "filters">("luts");
const listRef = ref<HTMLDivElement | null>(null);
const catalogItems = ref<LutCatalogItem[]>([]);
const catalogCategories = ref<string[]>([]);
const lutsDirExists = ref(true);
const catalogLoading = ref(false);
const catalogError = ref("");

const selectedCategory = ref<string>("__all__");
const searchQuery = ref("");
const favoritesOnly = ref(false);
const favorites = ref<Set<string>>(loadFavorites());

function loadFavorites(): Set<string> {
  try {
    const raw = window.localStorage?.getItem(FAVORITES_STORAGE_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return new Set(parsed.filter((x) => typeof x === "string"));
    }
  } catch {
    /* localStorage unavailable */
  }
  return new Set();
}

function saveFavorites() {
  try {
    window.localStorage?.setItem(
      FAVORITES_STORAGE_KEY,
      JSON.stringify(Array.from(favorites.value))
    );
  } catch {
    /* ignore storage quota errors */
  }
}

function toggleFavorite(id: string) {
  const next = new Set(favorites.value);
  if (next.has(id)) {
    next.delete(id);
  } else {
    next.add(id);
  }
  favorites.value = next;
  saveFavorites();
}

const catalogCount = computed(() => catalogItems.value.length);
const favoriteCount = computed(() => favorites.value.size);

const rootFileCount = computed(
  () => catalogItems.value.filter((item) => !item.category).length
);

const categoryOptions = computed(() => {
  const counts = new Map<string, number>();
  for (const item of catalogItems.value) {
    if (!item.category) continue;
    counts.set(item.category, (counts.get(item.category) ?? 0) + 1);
  }
  return catalogCategories.value.map((cat) => ({
    key: cat,
    label: cat.replace(/\//g, " / "),
    count: counts.get(cat) ?? 0,
  }));
});

const filteredItems = computed(() => {
  const cat = selectedCategory.value;
  const q = searchQuery.value.trim().toLowerCase();
  const terms = q ? q.split(/\s+/).filter(Boolean) : [];

  return catalogItems.value.filter((item) => {
    if (favoritesOnly.value && !favorites.value.has(item.id)) return false;
    if (cat !== "__all__" && item.category !== cat) return false;
    if (terms.length > 0) {
      const haystack = `${item.name} ${item.category}`.toLowerCase();
      if (!terms.every((t) => haystack.includes(t))) return false;
    }
    return true;
  });
});

const activeFilteredIndex = computed(() =>
  filteredItems.value.findIndex((item) => item.id === props.lut.path)
);

const activeDisplayName = computed(() => {
  if (props.loadedMeta?.title) return props.loadedMeta.title;
  if (!props.lut.path) return "";
  const file = props.lut.path.split("/").pop() ?? props.lut.path;
  return file.replace(/\.cube$/i, "");
});

const activeCategoryLabel = computed(() => {
  if (!props.lut.path) return "";
  const parts = props.lut.path.split("/");
  if (parts.length <= 1) return "Root Folder";
  return parts.slice(0, -1).join(" / ");
});

function emitLut(patch: Partial<LutState>) {
  emit("update-lut", {
    enabled: props.lut.enabled,
    path: props.lut.path,
    strength: props.lut.strength,
    placement: props.lut.placement,
    ...patch,
  });
}

function cloneFilters(): FiltersState {
  return {
    enabled: props.filters.enabled,
    master_strength: props.filters.master_strength,
    split_toning: { ...props.filters.split_toning },
    film_finish: { ...props.filters.film_finish },
    halation: { ...props.filters.halation },
    diffusion: { ...props.filters.diffusion },
    detail: { ...props.filters.detail },
    denoise: { ...props.filters.denoise },
  };
}

const hasAnyFilterValue = computed(() => {
  const f = props.filters;
  return (
    f.split_toning.strength > 0.001 ||
    f.film_finish.vintage_fade > 0.001 ||
    f.film_finish.bleach_bypass > 0.001 ||
    f.halation.intensity > 0.001 ||
    f.diffusion.intensity > 0.001 ||
    Math.abs(f.detail.clarity) > 0.001 ||
    f.detail.usm_amount > 0.001 ||
    f.denoise.strength > 0.001
  );
});

const hasActiveFilters = computed(
  () => props.filters.enabled && props.filters.master_strength > 0.001 && hasAnyFilterValue.value
);

function clampNum(raw: string, min: number, max: number, fallback: number): number {
  const v = Number(raw);
  if (!Number.isFinite(v)) return fallback;
  return Math.max(min, Math.min(max, v));
}

function formatSigned(val: number): string {
  return (val >= 0 ? "+" : "") + val.toFixed(2);
}

function updateFilters(patch: Partial<Pick<FiltersState, "enabled" | "master_strength">>) {
  const next = cloneFilters();
  if (patch.enabled !== undefined) next.enabled = patch.enabled;
  if (patch.master_strength !== undefined) next.master_strength = patch.master_strength;
  emit("update-filters", next);
}

function updateSplitToning(patch: Partial<FiltersState["split_toning"]>) {
  const next = cloneFilters();
  next.enabled = true;
  Object.assign(next.split_toning, patch);
  emit("update-filters", next);
}

function updateFilmFinish(patch: Partial<FiltersState["film_finish"]>) {
  const next = cloneFilters();
  next.enabled = true;
  Object.assign(next.film_finish, patch);
  emit("update-filters", next);
}

function updateHalation(patch: Partial<FiltersState["halation"]>) {
  const next = cloneFilters();
  next.enabled = true;
  Object.assign(next.halation, patch);
  emit("update-filters", next);
}

function updateDiffusion(patch: Partial<FiltersState["diffusion"]>) {
  const next = cloneFilters();
  next.enabled = true;
  Object.assign(next.diffusion, patch);
  emit("update-filters", next);
}

function updateDetail(patch: Partial<FiltersState["detail"]>) {
  const next = cloneFilters();
  next.enabled = true;
  Object.assign(next.detail, patch);
  emit("update-filters", next);
}

function updateDenoise(patch: Partial<FiltersState["denoise"]>) {
  const next = cloneFilters();
  next.enabled = true;
  Object.assign(next.denoise, patch);
  emit("update-filters", next);
}

function resetFilters() {
  emit("update-filters", {
    enabled: false,
    master_strength: 1.0,
    split_toning: {
      shadow_color: "#1e3a5f",
      highlight_color: "#f59e0b",
      balance: 0.0,
      strength: 0.0,
    },
    film_finish: {
      vintage_fade: 0.0,
      bleach_bypass: 0.0,
    },
    halation: {
      intensity: 0.0,
      threshold: 0.78,
      radius_pct: 1.2,
      warmth: 0.85,
    },
    diffusion: {
      intensity: 0.0,
      radius_pct: 1.5,
      mode: "pro_mist",
    },
    detail: {
      clarity: 0.0,
      usm_amount: 0.0,
      usm_radius_pct: 0.25,
      usm_threshold: 0.02,
    },
    denoise: {
      strength: 0.0,
      radius_pct: 0.45,
      edge_threshold: 0.12,
    },
  });
}

function selectLut(item: LutCatalogItem) {
  emitLut({ enabled: true, path: item.id });
}

function clearLut() {
  emitLut({ enabled: false, path: "" });
}

function onToggleEnabled(checked: boolean) {
  emitLut({ enabled: checked });
}

function onStrengthInput(raw: string) {
  const parsed = Math.max(0, Math.min(1, Number(raw) || 0));
  emitLut({ strength: parsed });
}

function onPlacementChange(placement: "post" | "pre") {
  if (props.lut.placement === placement) return;
  emitLut({ placement });
}

function scrollSelectedIntoView() {
  nextTick(() => {
    const container = listRef.value;
    if (!container || !props.lut.path) return;
    const rows = container.querySelectorAll<HTMLElement>("[data-lut-id]");
    for (const row of rows) {
      if (row.dataset.lutId === props.lut.path) {
        row.scrollIntoView({ block: "nearest" });
        break;
      }
    }
  });
}

function stepSelection(delta: number) {
  const items = filteredItems.value;
  if (items.length === 0) return;
  const cur = activeFilteredIndex.value;
  let nextIdx: number;
  if (cur < 0) {
    nextIdx = delta > 0 ? 0 : items.length - 1;
  } else {
    nextIdx = (cur + delta + items.length) % items.length;
  }
  selectLut(items[nextIdx]);
  scrollSelectedIntoView();
}

function onListKeyDown(ev: KeyboardEvent) {
  if (ev.key === "ArrowDown") {
    ev.preventDefault();
    ev.stopPropagation();
    stepSelection(1);
  } else if (ev.key === "ArrowUp") {
    ev.preventDefault();
    ev.stopPropagation();
    stepSelection(-1);
  }
}

async function loadCatalog(forceRefresh = false) {
  catalogLoading.value = true;
  catalogError.value = "";
  try {
    const res = await fetchLutCatalog(forceRefresh);
    lutsDirExists.value = res.luts_dir_exists;
    catalogItems.value = res.items;
    catalogCategories.value = res.categories;
    if (
      selectedCategory.value !== "__all__" &&
      selectedCategory.value !== "" &&
      !res.categories.includes(selectedCategory.value)
    ) {
      selectedCategory.value = "__all__";
    }
  } catch (err: any) {
    catalogError.value = String(err?.message ?? "Failed to fetch LUT library.");
  } finally {
    catalogLoading.value = false;
  }
}

async function refreshCatalog() {
  clearClientLutCache();
  await loadCatalog(true);
  emit("catalog-refreshed");
}

onMounted(() => {
  loadCatalog(false);
});

defineExpose({
  refreshCatalog,
});
</script>

<style scoped>
.gfp-root {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.gfp-subtabs {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 4px;
  padding: 3px;
  background: #0e1015;
  border: 1px solid rgba(255, 255, 255, 0.08);
  border-radius: 7px;
}

.gfp-subtab-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 6px 8px;
  border: none;
  border-radius: 5px;
  background: transparent;
  color: #94a3b8;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
}

.gfp-subtab-btn:hover {
  color: #e2e8f0;
}

.gfp-subtab-btn.active {
  background: #1e3a8a;
  color: #eff6ff;
}

.gfp-active-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #38bdf8;
  box-shadow: 0 0 6px rgba(56, 189, 248, 0.8);
}

.gfp-color-row {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px;
}

.gfp-color-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 11px;
  color: #cbd5e1;
}

.gfp-color-swatch-wrap {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 3px 6px;
  border-radius: 5px;
  background: #0e1015;
  border: 1px solid rgba(255, 255, 255, 0.1);
}

.gfp-color-input {
  width: 24px;
  height: 20px;
  padding: 0;
  border: none;
  background: transparent;
  cursor: pointer;
}

.gfp-hex-val {
  font-size: 10px;
  font-family: ui-monospace, monospace;
  color: #94a3b8;
}

.gfp-card {
  background: rgba(255, 255, 255, 0.03);
  border: 1px solid rgba(255, 255, 255, 0.06);
  border-radius: 8px;
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.gfp-row-between {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.gfp-inline-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.gfp-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: #93c5fd;
}

.gfp-count-pill {
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(59, 130, 246, 0.18);
  color: #93c5fd;
  font-size: 10px;
  font-weight: 700;
}

.gfp-switch-label {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  color: #cbd5e1;
  cursor: pointer;
}

.gfp-btn {
  padding: 4px 10px;
  border-radius: 5px;
  border: 1px solid rgba(255, 255, 255, 0.15);
  background: #2d3039;
  color: #f1f5f9;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease;
}

.gfp-btn:hover:not(:disabled) {
  background: #3b3f4b;
  border-color: rgba(255, 255, 255, 0.28);
}

.gfp-btn:disabled {
  opacity: 0.45;
  cursor: default;
}

.gfp-btn-sm {
  padding: 3px 7px;
  font-size: 10px;
}

.gfp-btn-fav-active {
  background: rgba(234, 179, 8, 0.22);
  border-color: rgba(250, 204, 21, 0.55);
  color: #fde047;
}

.gfp-active-box {
  padding: 8px 10px;
  border-radius: 6px;
  background: rgba(14, 16, 21, 0.85);
  border: 1px solid rgba(255, 255, 255, 0.08);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.gfp-active-box.gfp-active-on {
  border-color: rgba(59, 130, 246, 0.45);
  background: rgba(30, 58, 138, 0.18);
}

.gfp-active-name {
  font-size: 12px;
  font-weight: 600;
  color: #f8fafc;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.gfp-active-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.gfp-meta-cat {
  font-size: 10px;
  color: #94a3b8;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.gfp-chip {
  flex: 0 0 auto;
  padding: 1px 6px;
  border-radius: 4px;
  font-size: 10px;
  font-family: ui-monospace, monospace;
  background: rgba(59, 130, 246, 0.2);
  color: #93c5fd;
}

.gfp-chip-loading {
  background: rgba(217, 119, 6, 0.25);
  color: #fcd34d;
}

.gfp-active-empty {
  font-size: 11px;
  color: #94a3b8;
}

.gfp-warning {
  padding: 6px 8px;
  border-radius: 5px;
  background: rgba(217, 119, 6, 0.18);
  border: 1px solid rgba(245, 158, 11, 0.4);
  color: #fde68a;
  font-size: 11px;
}

.gfp-control {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.gfp-slider-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.gfp-slider-label {
  font-size: 11px;
  color: #cbd5e1;
}

.gfp-slider-val {
  font-size: 11px;
  font-family: ui-monospace, monospace;
  color: #60a5fa;
}

.gfp-slider-hint {
  font-size: 10px;
  color: #94a3b8;
}

.gfp-range {
  width: 100%;
  accent-color: #3b82f6;
  cursor: pointer;
}

.gfp-segmented {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 4px;
  padding: 2px;
  background: #0e1015;
  border: 1px solid rgba(255, 255, 255, 0.08);
  border-radius: 6px;
}

.gfp-seg-btn {
  padding: 5px 8px;
  border: none;
  border-radius: 4px;
  background: transparent;
  color: #94a3b8;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
}

.gfp-seg-btn:hover {
  color: #e2e8f0;
}

.gfp-seg-btn.active {
  background: #2563eb;
  color: #fff;
}

.gfp-select {
  width: 100%;
  background: #222530;
  border: 1px solid rgba(255, 255, 255, 0.15);
  border-radius: 5px;
  color: #f1f5f9;
  padding: 5px 8px;
  font-size: 11px;
  outline: none;
}

.gfp-search-row {
  display: flex;
  align-items: center;
  gap: 5px;
}

.gfp-search-wrap {
  position: relative;
  flex: 1 1 auto;
  min-width: 0;
}

.gfp-search-input {
  width: 100%;
  box-sizing: border-box;
  background: #11131a;
  border: 1px solid rgba(255, 255, 255, 0.15);
  border-radius: 5px;
  color: #f1f5f9;
  padding: 5px 24px 5px 8px;
  font-size: 11px;
  outline: none;
}

.gfp-search-input:focus {
  border-color: #3b82f6;
}

.gfp-search-clear {
  position: absolute;
  right: 4px;
  top: 50%;
  transform: translateY(-50%);
  border: none;
  background: transparent;
  color: #94a3b8;
  font-size: 14px;
  line-height: 1;
  cursor: pointer;
  padding: 2px 4px;
}

.gfp-search-clear:hover {
  color: #f8fafc;
}

.gfp-list-meta {
  display: flex;
  justify-content: space-between;
  font-size: 10px;
  color: #64748b;
}

.gfp-lut-list {
  max-height: 290px;
  overflow-y: auto;
  background: #0e1015;
  border: 1px solid rgba(255, 255, 255, 0.08);
  border-radius: 6px;
  padding: 4px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  outline: none;
}

.gfp-lut-list:focus {
  border-color: rgba(59, 130, 246, 0.55);
}

.gfp-lut-item {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 7px;
  border-radius: 4px;
  cursor: pointer;
  border: 1px solid transparent;
  transition: background 0.1s ease;
}

.gfp-lut-item:hover {
  background: rgba(255, 255, 255, 0.06);
}

.gfp-lut-item.selected {
  background: rgba(37, 99, 235, 0.25);
  border-color: rgba(59, 130, 246, 0.55);
}

.gfp-star-btn {
  flex: 0 0 auto;
  border: none;
  background: transparent;
  color: #475569;
  font-size: 13px;
  line-height: 1;
  cursor: pointer;
  padding: 0 2px;
}

.gfp-star-btn:hover {
  color: #fde047;
}

.gfp-star-btn.starred {
  color: #facc15;
}

.gfp-lut-text {
  min-width: 0;
  flex: 1 1 auto;
}

.gfp-lut-name {
  font-size: 11px;
  font-weight: 500;
  color: #e2e8f0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.gfp-lut-item.selected .gfp-lut-name {
  color: #fff;
  font-weight: 600;
}

.gfp-lut-cat {
  font-size: 9.5px;
  color: #64748b;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.gfp-empty {
  padding: 16px 10px;
  text-align: center;
  font-size: 11px;
  color: #94a3b8;
  background: #0e1015;
  border: 1px solid rgba(255, 255, 255, 0.06);
  border-radius: 6px;
}

.gfp-hint {
  font-size: 10px;
  color: #64748b;
}
</style>
