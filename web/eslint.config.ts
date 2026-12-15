import { globalIgnores } from 'eslint/config'
import { defineConfigWithVueTs, vueTsConfigs } from '@vue/eslint-config-typescript'
import pluginVitest from '@vitest/eslint-plugin'
import pluginVue from 'eslint-plugin-vue'
import pluginA11y from 'eslint-plugin-vuejs-accessibility'

export default defineConfigWithVueTs(
  { name: 'app/files-to-lint', files: ['**/*.{vue,ts,mts,tsx}'] },

  globalIgnores(['**/dist/**', '**/coverage/**', '**/test-results/**', '**/playwright-report/**']),

  ...pluginVue.configs['flat/recommended'],
  vueTsConfigs.recommended,

  // Accessibility: every rule of the plugin's recommended set, plus the two it leaves off
  // that catch a hidden-but-focusable control.
  ...pluginA11y.configs['flat/recommended'],
  {
    name: 'app/accessibility',
    files: ['**/*.vue'],
    rules: {
      // A label that wraps its control is a valid association, as is `for` + `id`.
      'vuejs-accessibility/label-has-for': ['error', { required: { some: ['nesting', 'id'] } }],
      'vuejs-accessibility/no-aria-hidden-on-focusable': 'error',
      'vuejs-accessibility/no-role-presentation-on-focusable': 'error',
      // No HTML sinks: everything from the API renders as text.
      'vue/no-v-html': 'error',
      // The CSP has no 'unsafe-inline' for styles; style through classes and tokens.
      'vue/no-static-inline-styles': 'error',
      // Formatting is not this config's job.
      'vue/max-attributes-per-line': 'off',
      'vue/singleline-html-element-content-newline': 'off',
      'vue/html-self-closing': 'off',
      'vue/html-indent': 'off',
      'vue/html-closing-bracket-newline': 'off',
      'vue/multiline-html-element-content-newline': 'off',
    },
  },

  { ...pluginVitest.configs.recommended, files: ['src/**/__tests__/*'] },
)
