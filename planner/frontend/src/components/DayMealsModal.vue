<script setup>
import { computed, ref, watch } from 'vue'

const props = defineProps({
  date: String,
  household: Array,
  attendance: Array,
  dayContexts: Object, // { breakfast: {...}, lunch: {...}, dinner: {...} }
  dayNote: String,
})

const emit = defineEmits(['close', 'toggle-meal-planned', 'toggle-user-attending', 'save-day-note'])

const noteDraft = ref(props.dayNote || '')
watch(
  () => props.dayNote,
  (note, oldNote) => {
    // Don't replace what is being typed
    if (noteDraft.value.trim() === (oldNote || '').trim()) noteDraft.value = note || ''
  }
)

const noteFailed = ref(false)
let pendingNote = null // { text, saved }: leaving the box and then pressing Done saves it once

/** Resolves to whether the note is saved. */
function commitModalNote() {
  const text = noteDraft.value.trim()
  if (pendingNote?.text === text) return pendingNote.saved
  if (text === (props.dayNote || '').trim()) return Promise.resolve(true)
  const saved = new Promise((resolve) => emit('save-day-note', props.date, text, resolve))
  const pending = { text, saved }
  pendingNote = pending
  saved.then((ok) => {
    if (pendingNote !== pending) return
    pendingNote = null
    noteFailed.value = !ok
  })
  return saved
}

async function closeModal() {
  if (await commitModalNote()) emit('close')
}

/** The browser ticks a box right away; untick it again when the change didn't go through. */
function toggleMeal(mealKey, box) {
  emit('toggle-meal-planned', mealKey, box.checked, (ok) => {
    if (!ok) box.checked = isMealPlanned(mealKey)
  })
}

function toggleAttending(mealKey, userId, box) {
  emit('toggle-user-attending', mealKey, userId, box.checked, (ok) => {
    if (!ok) box.checked = isAttending(mealKey, userId)
  })
}

const meals = [
  { key: 'breakfast', label: 'Breakfast' },
  { key: 'lunch', label: 'Lunch' },
  { key: 'dinner', label: 'Dinner' },
]

const formattedDate = computed(() => {
  if (!props.date) return ''
  const [y, m, d] = props.date.split('-').map(Number)
  return new Date(y, m - 1, d).toLocaleDateString('en-US', {
    weekday: 'long',
    month: 'long',
    day: 'numeric',
    year: 'numeric',
  })
})

const activeHousehold = computed(() =>
  (props.household || []).filter((m) => m.active !== false)
)

function isMealPlanned(mealKey) {
  const ctx = props.dayContexts?.[mealKey]
  if (ctx && typeof ctx.is_planned === 'boolean') return ctx.is_planned
  return mealKey === 'dinner'
}

function getUserEntry(mealKey, userId) {
  return (props.attendance || []).find(
    (a) => a.date === props.date && a.meal_type === mealKey && a.mealie_user_id === userId
  )
}

function isAttending(mealKey, userId) {
  const entry = getUserEntry(mealKey, userId)
  return entry ? entry.status === 'home' : true
}
</script>

<template>
  <div class="modal-backdrop" @click.self="closeModal">
    <div class="modal-box" style="max-width: 540px">
      <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px">
        <div>
          <h2 style="margin: 0; font-size: 1.15rem">{{ formattedDate }}</h2>
          <div style="font-size: 0.8rem; color: var(--muted)">
            Choose which meals to plan and who will be eating
          </div>
        </div>
        <button @click="closeModal">Done</button>
      </div>

      <div style="margin-bottom: 12px">
        <label style="display: block; font-size: 0.8rem; font-weight: 600; color: var(--muted); margin-bottom: 4px">
          📝 Day Notes
        </label>
        <textarea
          v-model="noteDraft"
          rows="2"
          placeholder="Add notes for this day..."
          style="width: 100%; border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 0.875rem; font-family: inherit; resize: vertical"
          maxlength="2000"
          @blur="commitModalNote"
        ></textarea>
        <div v-if="noteFailed" class="error-msg" role="alert" style="margin: 4px 0 0">
          The note isn't saved. Done tries again, or
          <button type="button" style="padding: 2px 8px; font-size: 0.78rem" @click="emit('close')">Close without saving</button>
        </div>
      </div>

      <div
        v-for="meal in meals"
        :key="meal.key"
        style="border: 1px solid var(--border); border-radius: 10px; padding: 12px; margin-bottom: 12px"
        :style="{ background: isMealPlanned(meal.key) ? '#fff' : '#f8fafc' }"
      >
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px">
          <strong style="font-size: 1rem">{{ meal.label }}</strong>
          <label style="display: flex; align-items: center; gap: 6px; cursor: pointer; font-size: 0.85rem; font-weight: 600">
            <input
              type="checkbox"
              :checked="isMealPlanned(meal.key)"
              @change="toggleMeal(meal.key, $event.target)"
            />
            Plan food for {{ meal.label.toLowerCase() }}
          </label>
        </div>

        <div
          style="display: flex; gap: 12px; flex-wrap: wrap"
          :style="{ opacity: isMealPlanned(meal.key) ? 1 : 0.55 }"
        >
          <label
            v-for="member in activeHousehold"
            :key="member.mealie_user_id"
            style="display: flex; align-items: center; gap: 6px; padding: 6px 10px; border-radius: 8px; border: 1px solid var(--border); cursor: pointer; background: #fff"
          >
            <input
              type="checkbox"
              :checked="isAttending(meal.key, member.mealie_user_id)"
              @change="toggleAttending(meal.key, member.mealie_user_id, $event.target)"
            />
            <span
              class="diner-badge home"
              :style="{ backgroundColor: member.color_code, padding: '2px 7px' }"
            >
              {{ member.initials }}
            </span>
            <span style="font-size: 0.875rem; font-weight: 500">{{ member.display_name }}</span>
          </label>
        </div>
      </div>
    </div>
  </div>
</template>
