<script setup lang="ts">
// A select with TextField's label, hint and error rules.
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'

import AppIcon from './AppIcon.vue'

const model = defineModel<string>({ required: true })
const props = withDefaults(
  defineProps<{
    id: string
    label: string
    options: { value: string; label: string }[]
    hint?: string
    error?: string
  }>(),
  { hint: undefined, error: undefined },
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
    <label class="type-label" :for="id">{{ label }}</label>
    <p v-if="hint" :id="`${id}-hint`" class="type-caption secondary">{{ hint }}</p>
    <p v-if="error" :id="`${id}-error`" class="field__error">
      <AppIcon name="error" :size="16" class="field__icon" />
      <span><span class="visually-hidden">{{ t('notice.errorField') }} </span>{{ error }}</span>
    </p>
    <select
      :id="id"
      v-model="model"
      class="input"
      :name="id"
      :aria-invalid="error ? 'true' : undefined"
      :aria-describedby="describedBy"
    >
      <option v-for="option in options" :key="option.value" :value="option.value">
        {{ option.label }}
      </option>
    </select>
  </div>
</template>

<style scoped>
.field__icon {
  margin-top: 2px;
}
</style>
