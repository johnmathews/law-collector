<script setup lang="ts">
// TextField: a visible label, an optional hint, then the error (between the hint and the
// input, so it is heard before the value), then the input. Hint and error are tied to
// the input by aria-describedby; the error has an icon, words and a hidden "Error:".
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'

import AppIcon from './AppIcon.vue'

const model = defineModel<string>({ required: true })
const props = withDefaults(
  defineProps<{
    id: string
    label: string
    hint?: string
    error?: string
    type?: string
    autocomplete?: string
    placeholder?: string
    optional?: boolean
    mono?: boolean
    spellcheck?: boolean
    inputmode?: 'text' | 'email' | 'url'
  }>(),
  {
    hint: undefined,
    error: undefined,
    type: 'text',
    autocomplete: 'off',
    placeholder: undefined,
    inputmode: undefined,
  },
)
const { t } = useI18n()

const describedBy = computed(
  () =>
    [props.hint ? `${props.id}-hint` : '', props.error ? `${props.id}-error` : '']
      .filter(Boolean)
      .join(' ') || undefined,
)
</script>

<template>
  <div class="field">
    <label class="type-label" :for="id">
      {{ label }}<span v-if="optional" class="field__optional"> {{ t('keys.form.optional') }}</span>
    </label>
    <p v-if="hint" :id="`${id}-hint`" class="type-caption secondary">{{ hint }}</p>
    <p v-if="error" :id="`${id}-error`" class="field__error">
      <AppIcon name="error" :size="16" class="field__icon" />
      <span><span class="visually-hidden">{{ t('notice.errorField') }} </span>{{ error }}</span>
    </p>
    <input
      :id="id"
      v-model="model"
      class="input"
      :class="{ 'input--mono': mono }"
      :type="type"
      :name="id"
      :autocomplete="autocomplete"
      :placeholder="placeholder"
      :inputmode="inputmode"
      :spellcheck="spellcheck"
      :aria-invalid="error ? 'true' : undefined"
      :aria-describedby="describedBy"
    />
  </div>
</template>

<style scoped>
.field__icon {
  margin-top: 2px;
}
</style>
