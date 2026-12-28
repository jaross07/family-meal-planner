<script setup>
import { reactive, ref } from 'vue'
import { toIso } from '../utils'

const props = defineProps({
  rules: Array,
  household: Array,
  currentUser: Object,
  hiddenRecipes: Array,
  familyEvents: Array,
})

const emit = defineEmits([
  'close',
  'create-rule',
  'delete-rule',
  'add-exception',
  'update-member',
  'update-preferences',
  'unhide-recipe',
  'create-family-event',
  'delete-family-event',
])

const weekdays = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']

const activeMembers = () => (props.household || []).filter((m) => m.active !== false)

const newRule = reactive({
  mealie_user_id: 'ALL',
  weekday: 2,
  meal_type: 'dinner',
  status: 'out',
  start_date: toIso(new Date()),
  end_date: '',
  label: '',
})

const prefs = reactive({
  week_start_day: props.currentUser?.week_start_day ?? 0,
  calendar_view: props.currentUser?.calendar_view ?? 'month',
  default_view: props.currentUser?.default_view ?? 'planner',
})
const prefsSaved = ref(false)

const exceptionDates = reactive({})
const newFamilyEvent = reactive({ month: 1, day: 1, label: '', emoji: '🎂' })
const monthNames = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

function submitFamilyEvent() {
  const typed = newFamilyEvent.label
  if (!typed.trim()) return
  emit('create-family-event', {
    month: Number(newFamilyEvent.month),
    day: Number(newFamilyEvent.day),
    label: newFamilyEvent.label.trim(),
    emoji: newFamilyEvent.emoji || '🎉',
  }, (ok) => {
    if (ok && newFamilyEvent.label === typed) newFamilyEvent.label = ''
  })
}
const savedMemberId = ref('')

function submitRule() {
  const typed = newRule.label
  if (!typed.trim()) return
  const targetIds =
    newRule.mealie_user_id === 'ALL'
      ? activeMembers().map((m) => m.mealie_user_id)
      : [newRule.mealie_user_id]

  emit('create-rule', {
    user_ids: targetIds,
    weekday: newRule.weekday,
    meal_type: newRule.meal_type,
    status: newRule.status,
    start_date: newRule.start_date,
    end_date: newRule.end_date || null,
    label: newRule.label.trim(),
  }, (ok) => {
    if (ok && newRule.label === typed) newRule.label = ''
  })
}

function savePreferences() {
  emit('update-preferences', {
    week_start_day: Number(prefs.week_start_day),
    calendar_view: prefs.calendar_view,
    default_view: prefs.default_view,
  }, (ok) => {
    if (!ok) return
    prefsSaved.value = true
    setTimeout(() => (prefsSaved.value = false), 1800)
  })
}

function saveMember(member, onFail) {
  emit('update-member', member.mealie_user_id, {
    display_name: member.display_name,
    initials: member.initials,
    color_code: member.color_code,
    active: member.active,
  }, (ok) => {
    if (!ok) return onFail?.()
    savedMemberId.value = member.mealie_user_id
    setTimeout(() => {
      if (savedMemberId.value === member.mealie_user_id) savedMemberId.value = ''
    }, 1800)
  })
}

function toggleMemberActive(member, checked) {
  member.active = checked
  saveMember(member, () => { member.active = !checked })
}

function userName(uid) {
  return props.household.find((u) => u.mealie_user_id === uid)?.display_name || uid
}
</script>

<template>
  <div class="modal-backdrop" @click.self="emit('close')">
    <div class="modal-box">
      <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px">
        <h2 style="margin: 0; font-size: 1.2rem">Configure Calendar, Household &amp; Rules</h2>
        <button @click="emit('close')">Close</button>
      </div>

      <!-- Personal Calendar Display Preferences -->
      <div class="panel-section">
        <h3 style="margin: 0 0 8px; font-size: 0.95rem">My Calendar Preferences</h3>
        <div style="display: flex; gap: 10px; flex-wrap: wrap; align-items: center">
          <label style="font-size: 0.85rem">
            Week starts on:
            <select v-model.number="prefs.week_start_day" style="margin-left: 4px">
              <option :value="0">Sunday</option>
              <option :value="1">Monday</option>
            </select>
          </label>
          <label style="font-size: 0.85rem">
            Calendar span:
            <select v-model="prefs.calendar_view" style="margin-left: 4px">
              <option value="month">Month</option>
              <option value="2week">2 Weeks</option>
              <option value="1week">1 Week</option>
            </select>
          </label>
          <label style="font-size: 0.85rem">
            Default mode:
            <select v-model="prefs.default_view" style="margin-left: 4px">
              <option value="planner">Planner</option>
              <option value="ratings">Ratings</option>
            </select>
          </label>
          <button class="primary" @click="savePreferences">Save Preferences</button>
          <span v-if="prefsSaved" style="color: var(--success); font-size: 0.8rem">Saved!</span>
        </div>
      </div>

      <!-- Household Visibility & Badge Configuration -->
      <div class="panel-section">
        <h3 style="margin: 0 0 4px; font-size: 0.95rem">Household Members on Calendar</h3>
        <p style="margin: 0 0 10px; font-size: 0.8rem; color: var(--muted)">
          Check who appears on the calendar and counts toward meal recommendations.
        </p>

        <div
          v-for="member in household"
          :key="member.mealie_user_id"
          style="display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 8px; padding: 6px 8px; border: 1px solid var(--border); border-radius: 8px"
        >
          <label style="display: flex; align-items: center; gap: 6px; cursor: pointer; min-width: 82px; font-size: 0.85rem; font-weight: 600">
            <input
              type="checkbox"
              :checked="member.active !== false"
              @change="toggleMemberActive(member, $event.target.checked)"
            />
            Show
          </label>
          <input v-model="member.display_name" placeholder="Name" style="width: 135px" />
          <input v-model="member.initials" placeholder="Initials" maxlength="4" style="width: 68px" />
          <input v-model="member.color_code" type="color" style="width: 44px; height: 34px; padding: 2px" />
          <button @click="saveMember(member)">Save</button>
          <span v-if="savedMemberId === member.mealie_user_id" style="color: var(--success); font-size: 0.8rem">
            Saved!
          </span>
        </div>
      </div>

      <!-- Add New Recurring Rule (with "All" option) -->
      <div class="panel-section">
        <h3 style="margin: 0 0 8px; font-size: 0.95rem">Add Recurring Schedule Rule</h3>
        <div style="display: flex; gap: 8px; flex-wrap: wrap; align-items: center">
          <select v-model="newRule.mealie_user_id">
            <option value="ALL">All Household Members</option>
            <option v-for="u in activeMembers()" :key="u.mealie_user_id" :value="u.mealie_user_id">
              {{ u.display_name }}
            </option>
          </select>
          <select v-model.number="newRule.weekday">
            <option v-for="(name, idx) in weekdays" :key="idx" :value="idx">{{ name }}</option>
          </select>
          <select v-model="newRule.meal_type">
            <option value="dinner">Dinner</option>
            <option value="lunch">Lunch</option>
            <option value="breakfast">Breakfast</option>
          </select>
          <select v-model="newRule.status">
            <option value="out">Out</option>
            <option value="away">Away</option>
            <option value="home">Home</option>
          </select>
          <input v-model="newRule.label" placeholder="Label (e.g. Dance class)" style="min-width: 170px" />
          <input v-model="newRule.start_date" type="date" title="Start date" />
          <input v-model="newRule.end_date" type="date" title="Optional end date" />
          <button class="primary" @click="submitRule">Add Rule</button>
        </div>
      </div>

      <!-- Existing Rules List -->
      <div>
        <h3 style="margin: 0 0 8px; font-size: 0.95rem">Active Rules</h3>
        <div v-if="!rules.length" style="color: var(--muted); font-size: 0.875rem">No recurring rules yet.</div>
        <div
          v-for="rule in rules"
          :key="rule.id"
          style="border: 1px solid var(--border); border-radius: 8px; padding: 10px; margin-bottom: 8px"
        >
          <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap">
            <div>
              <strong>{{ userName(rule.mealie_user_id) }}</strong> &bull;
              Every {{ weekdays[rule.weekday] }} ({{ rule.meal_type }}) &rarr;
              <strong>{{ rule.status }}</strong> — <em>{{ rule.label }}</em>
            </div>
            <button class="danger" @click="emit('delete-rule', rule.id)">Delete</button>
          </div>

          <div style="display: flex; gap: 6px; align-items: center; margin-top: 8px; flex-wrap: wrap">
            <input v-model="exceptionDates[rule.id]" type="date" />
            <button @click="exceptionDates[rule.id] && emit('add-exception', rule.id, exceptionDates[rule.id])">
              Skip 1 Date
            </button>
            <span v-if="rule.exceptions?.length" style="font-size: 0.78rem; color: var(--muted)">
              Skipped: {{ rule.exceptions.join(', ') }}
            </span>
          </div>
        </div>
      </div>

      <!-- Custom Annual Family Dates (Birthdays, Anniversaries) -->
      <div class="panel-section" style="margin-top: 16px; border-top: 1px solid var(--border); padding-top: 12px">
        <h3 style="margin: 0 0 6px; font-size: 0.95rem">Custom Family Dates (Annual)</h3>
        <div style="font-size: 0.8rem; color: var(--muted); margin-bottom: 8px">
          US Federal Holidays appear automatically on the calendar. Add birthdays, anniversaries, or special family dates below:
        </div>
        <div style="display: flex; gap: 6px; flex-wrap: wrap; align-items: center; margin-bottom: 10px">
          <select v-model="newFamilyEvent.emoji" aria-label="Icon">
            <option value="🎂">🎂</option>
            <option value="💍">💍</option>
            <option value="🎉">🎉</option>
            <option value="🎓">🎓</option>
            <option value="✈️">✈️</option>
            <option value="🍽️">🍽️</option>
          </select>
          <select v-model.number="newFamilyEvent.month" aria-label="Month">
            <option v-for="(mName, idx) in monthNames" :key="idx" :value="idx + 1">{{ mName }}</option>
          </select>
          <input
            v-model.number="newFamilyEvent.day"
            type="number"
            min="1"
            max="31"
            style="width: 60px"
            aria-label="Day"
          />
          <input
            v-model="newFamilyEvent.label"
            placeholder="e.g. Henley's Birthday"
            style="flex: 1; min-width: 160px"
          />
          <button type="button" class="primary" @click="submitFamilyEvent">Add Date</button>
        </div>

        <div
          v-for="ev in familyEvents || []"
          :key="ev.id"
          style="display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 6px 8px; border: 1px solid var(--border); border-radius: 8px; margin-bottom: 6px"
        >
          <span style="font-size: 0.88rem">
            {{ ev.emoji }} <strong>{{ monthNames[ev.month - 1] }} {{ ev.day }}</strong> — {{ ev.label }}
          </span>
          <button type="button" class="danger" @click="emit('delete-family-event', ev.id)">Delete</button>
        </div>
      </div>

      <!-- Hidden / Blocked Recipes -->
      <div class="panel-section" style="margin-top: 16px; border-top: 1px solid var(--border); padding-top: 12px">
        <h3 style="margin: 0 0 6px; font-size: 0.95rem">Hidden Recipes</h3>
        <div v-if="!hiddenRecipes?.length" style="color: var(--muted); font-size: 0.85rem">
          No hidden recipes. Click <strong>🚫 Hide</strong> on any recipe card to block it from recommendations.
        </div>
        <div
          v-for="hr in hiddenRecipes || []"
          :key="hr.mealie_recipe_id"
          style="display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 6px 8px; border: 1px solid var(--border); border-radius: 8px; margin-bottom: 6px"
        >
          <span style="font-size: 0.88rem">{{ hr.name }}</span>
          <button type="button" @click="emit('unhide-recipe', hr)">Restore</button>
        </div>
      </div>
    </div>
  </div>
</template>
