import js from '@eslint/js'
import prettier from 'eslint-config-prettier'
import vue from 'eslint-plugin-vue'
import tseslint from 'typescript-eslint'
// eslint-plugin-vue 10's flat/essential no longer injects browser globals the
// way 9.x did, so `window`/`document`/`localStorage`/DOM types read as
// undefined (no-undef) across every component that touches the browser.
// `globals` is the standard companion package for flat-config ESLint setups
// -- one line, no runtime code, just the same global tables `env: browser`
// used to expand to under the old eslintrc format.
import globals from 'globals'

export default tseslint.config(
  { ignores: ['dist/**', 'node_modules/**', 'coverage/**'] },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  // `essential`, not `recommended`: the formatting half of eslint-plugin-vue
  // fights Prettier, and Prettier wins.
  ...vue.configs['flat/essential'],
  prettier,
  { languageOptions: { globals: globals.browser } },
  {
    files: ['**/*.vue'],
    languageOptions: { parserOptions: { parser: tseslint.parser } },
  },
  {
    rules: {
      // Single-word view names are the router's vocabulary, not a naming problem.
      'vue/multi-word-component-names': 'off',
      '@typescript-eslint/no-unused-vars': [
        'error',
        { argsIgnorePattern: '^_', varsIgnorePattern: '^_' },
      ],
      // Money must not be divided outside lib/format: a raw `/ 1_000_000` is
      // how a generated number reaches a chart unconverted.
      'no-restricted-syntax': [
        'error',
        {
          selector: 'BinaryExpression[operator="/"][right.value=1000000]',
          message: 'Convert micros through lib/format (formatUsd, usdNumber), never by division.',
        },
      ],
    },
  },
  {
    // The conversion lives here by design.
    files: ['src/lib/format.ts', 'src/lib/costSeries.ts', 'src/**/*.spec.ts'],
    rules: { 'no-restricted-syntax': 'off' },
  },
)
