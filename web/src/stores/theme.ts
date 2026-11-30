/* Theme preference. Three states, because 'system' is a real answer and
 * collapsing it to whichever the OS says today loses the user's choice. */

import { defineStore } from 'pinia'
import { ref, watchEffect } from 'vue'

export type ThemeChoice = 'system' | 'light' | 'dark'

const STORAGE_KEY = 'tokenomics.theme'

export const useThemeStore = defineStore('theme', () => {
  const choice = ref<ThemeChoice>(read())

  function read(): ThemeChoice {
    try {
      const stored = localStorage.getItem(STORAGE_KEY)
      return stored === 'light' || stored === 'dark' ? stored : 'system'
    } catch {
      return 'system'
    }
  }

  watchEffect(() => {
    const root = document.documentElement
    // 'system' removes the attribute rather than resolving it, so the CSS
    // prefers-color-scheme block stays live if the OS flips mid-session.
    if (choice.value === 'system') root.removeAttribute('data-theme')
    else root.setAttribute('data-theme', choice.value)

    try {
      if (choice.value === 'system') localStorage.removeItem(STORAGE_KEY)
      else localStorage.setItem(STORAGE_KEY, choice.value)
    } catch {
      /* private browsing */
    }
  })

  function cycle() {
    choice.value =
      choice.value === 'system' ? 'dark' : choice.value === 'dark' ? 'light' : 'system'
  }

  return { choice, cycle }
})
