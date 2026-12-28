<script setup>
import { computed, getCurrentInstance, onMounted, reactive, ref, watch } from 'vue'
import { ApiError, apiFetch, SIGNED_OUT_EVENT } from './api'
import { addMonths, latestOnly, parseIso, toIso, visibleRange } from './utils'
import CalendarView from './components/CalendarView.vue'
import DayMealsModal from './components/DayMealsModal.vue'
import DayPanel from './components/DayPanel.vue'
import HenleyReviewView from './components/HenleyReviewView.vue'
import IngestModal from './components/IngestModal.vue'
import RulesModal from './components/RulesModal.vue'
import ShoppingListView from './components/ShoppingListView.vue'
import WeekPlanModal from './components/WeekPlanModal.vue'

const authenticated = ref(false)
const checkingSession = ref(true)
const loginForm = reactive({ username: '', password: '' })
const loginError = ref('')
const loggingIn = ref(false)

const currentUser = ref(null)
const household = ref([])
const mealieUnavailable = ref(false)
const toastMessage = ref('')
const toastIsError = ref(false)

const darkMode = ref(
  localStorage.getItem('family_planner_theme') === 'dark' ||
  (!localStorage.getItem('family_planner_theme') && window.matchMedia('(prefers-color-scheme: dark)').matches)
)

function applyTheme(isDark) {
  document.documentElement.setAttribute('data-theme', isDark ? 'dark' : 'light')
}

function toggleDarkMode() {
  darkMode.value = !darkMode.value
  const theme = darkMode.value ? 'dark' : 'light'
  localStorage.setItem('family_planner_theme', theme)
  applyTheme(darkMode.value)
}

// Initial theme setup
applyTheme(darkMode.value)

const todayIso = toIso(new Date())
const anchorDate = ref(todayIso)
const viewMode = ref('month')
const weekStartDay = ref(0)
const mealType = ref('dinner')
const selectedDate = ref(todayIso)

const attendance = ref([])
const plannedMeals = ref([])
const holidaysList = ref([])
const familyEvents = ref([])
const contexts = reactive({})
const dayNotes = reactive({})
const rules = ref([])
const hiddenRecipes = ref([])
const recommendations = ref(null)
const myRatings = reactive({})
const myNotes = reactive({})
const familyNotes = ref({})
const ratingsLoaded = ref(false)
const appMode = ref('planner')
const shoppingRemainingCount = ref(0)
const henleyMealFilter = ref('all')
const loadingRecs = ref(false)
const recsError = ref('')
const planningRecipeId = ref(null)
const syncing = ref(false)
const showRulesModal = ref(false)
const showIngestModal = ref(false)
const showWeekModal = ref(false)
const showHeaderMenu = ref(false)
const dayModalDate = ref(null)

const mealiePublicUrl = ref('https://meals.nobleshrew.com')

let toastTimer = null

function notify(msg, isError = false) {
  clearTimeout(toastTimer)
  toastMessage.value = msg
  toastIsError.value = isError
  toastTimer = setTimeout(() => {
    toastMessage.value = ''
  }, isError ? 8000 : 3500)
}

function notifyError(err) {
  // Once signed out, the sign-in page is showing and says why
  if (authenticated.value) notify(err?.message || 'Something went wrong.', true)
}

// Every error a button, watcher or component doesn't handle itself ends up here, so a failed
// request never goes unnoticed.
getCurrentInstance().appContext.config.errorHandler = (err) => {
  console.error(err)
  notifyError(err)
}

const newRatingsRequest = latestOnly()

async function loadRatings() {
  const isStale = newRatingsRequest()
  const rData = await apiFetch('/api/ratings')
  if (isStale()) return
  clearRatings()
  for (const [rid, entry] of Object.entries(rData.my_ratings || {})) {
    myRatings[rid] = entry.score
    myNotes[rid] = entry.note || ''
  }
  familyNotes.value = rData.family_notes || {}
  ratingsLoaded.value = true
}

function clearRatings() {
  for (const rid of Object.keys(myRatings)) delete myRatings[rid]
  for (const rid of Object.keys(myNotes)) delete myNotes[rid]
}

async function loadInitialData() {
  const prof = await apiFetch('/api/profile')
  currentUser.value = prof.current_user
  household.value = prof.household
  if (prof.mealie_public_url) {
    mealiePublicUrl.value = prof.mealie_public_url
  }
  weekStartDay.value = prof.current_user.week_start_day ?? 0
  viewMode.value = prof.current_user.calendar_view || 'month'
  appMode.value = prof.current_user.default_view || 'planner'
  authenticated.value = true
  await Promise.all([loadVisibleRangeData(), loadRules(), loadDayDetails(), loadHiddenRecipes(), loadCategories(), loadShoppingCount()])
}

async function handleLogin() {
  loginError.value = ''
  loggingIn.value = true
  try {
    await apiFetch('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify(loginForm),
    })
    loginForm.password = ''
    await loadInitialData()
  } catch (err) {
    if (authenticated.value) notifyError(err)
    else loginError.value = err.message
  } finally {
    loggingIn.value = false
  }
}

async function handleLogout() {
  try {
    await apiFetch('/api/auth/logout', { method: 'POST' })
  } catch (err) {
    notifyError(err)
    return
  }
  authenticated.value = false
  currentUser.value = null
  forgetRatings()
}

/** The next person to sign in must not see, or save over their own, the ratings of this one. */
function forgetRatings() {
  newRatingsRequest() // drops an answer that is still on its way
  ratingsLoaded.value = false
  clearRatings()
}

const newRangeRequest = latestOnly()

// Counts note saves, with the last one for each day. Leaving the note box by pressing a month arrow
// saves and refreshes at once, so a refresh may have read the notes just before that save.
let noteSaves = 0
const lastNoteSave = {}

async function loadVisibleRangeData() {
  const isStale = newRangeRequest()
  const { start, end } = visibleRange(parseIso(anchorDate.value))
  const fromStr = toIso(start)
  const toStr = toIso(end)
  const range = `from=${fromStr}&to=${toStr}`
  // The selected day stays open next to the calendar when that moves on, so load that day as well
  const day = selectedDate.value
  const dayOutside = day < fromStr || day > toStr
  const ranges = dayOutside ? [range, `from=${day}&to=${day}`] : [range]
  const savesBefore = noteSaves
  const withSelectedDay = (path) => Promise.all(ranges.map((r) => apiFetch(`${path}?${r}`)))

  let answers
  try {
    answers = await Promise.all([
      withSelectedDay('/api/attendance'),
      withSelectedDay('/api/planned'),
      withSelectedDay('/api/day-notes'),
      apiFetch(`/api/contexts?${range}`),
      apiFetch(`/api/holidays?${range}`),
    ])
  } catch (err) {
    if (isStale()) return
    // This often follows a change that did go through, so say that only the refresh failed
    throw new ApiError(err.status, `Couldn't refresh the calendar: ${err.message}`)
  }
  if (isStale()) return
  const [attParts, planParts, noteParts, ctxList, holData] = answers
  attendance.value = attParts.flatMap((part) => part.items)
  plannedMeals.value = planParts.flatMap((part) => part.items || [])
  const notes = Object.assign({}, ...noteParts)
  for (const k of new Set([...Object.keys(dayNotes), ...Object.keys(notes)])) {
    if (lastNoteSave[k] > savesBefore) continue // saved since this refresh started
    if (notes[k]) dayNotes[k] = notes[k]
    else delete dayNotes[k]
  }
  holidaysList.value = holData.items || []
  familyEvents.value = holData.family_events || []
  for (const c of ctxList) {
    contexts[`${c.date}:${c.meal_type}`] = c
  }
}

async function loadShoppingCount() {
  try {
    const res = await apiFetch('/api/shopping')
    shoppingRemainingCount.value = (res.items || []).filter((i) => !i.checked).length
  } catch {
    // Non-fatal on initial load
  }
}

async function loadRules() {
  rules.value = await apiFetch('/api/rules')
}

async function loadCategories() {
  try {
    const res = await apiFetch('/api/categories')
    recipeCategories.value = res.items || []
  } catch (_) {
    recipeCategories.value = []
  }
}

async function loadHiddenRecipes() {
  const res = await apiFetch('/api/recipes/hidden')
  hiddenRecipes.value = res.items || []
}

const recipeSearchQuery = ref('')
const selectedCategory = ref('')
const recipeCategories = ref([])

const newDayRequest = latestOnly()

/** Shows its own error in the day panel, so it never throws. */
async function loadDayDetails(includeVetoed = false, searchOverride = null, categoryOverride = null) {
  if (searchOverride !== null) {
    recipeSearchQuery.value = searchOverride
  }
  if (categoryOverride !== null) {
    selectedCategory.value = categoryOverride
  }
  const isStale = newDayRequest()
  const day = selectedDate.value
  const meal = mealType.value
  loadingRecs.value = true
  recsError.value = ''
  if (recommendations.value?.date !== day || recommendations.value?.meal_type !== meal) {
    recommendations.value = null
  }
  try {
    const qParam = recipeSearchQuery.value.trim()
      ? `&q=${encodeURIComponent(recipeSearchQuery.value.trim())}`
      : ''
    const catParam = selectedCategory.value.trim()
      ? `&category=${encodeURIComponent(selectedCategory.value.trim())}`
      : ''
    const [ctx, recs] = await Promise.all([
      apiFetch(`/api/context?date=${day}&meal_type=${meal}`),
      apiFetch(
        `/api/recommendations?date=${day}&meal_type=${meal}&include_vetoed=${includeVetoed}${qParam}${catParam}`
      ),
      loadRatings(),
    ])
    if (isStale()) return
    contexts[`${day}:${meal}`] = ctx
    recommendations.value = recs
    mealieUnavailable.value = recs.mealie_available === false
  } catch (err) {
    if (isStale()) return
    recommendations.value = null
    recsError.value = err.message
  } finally {
    if (!isStale()) loadingRecs.value = false
  }
}

function navigateCalendar(delta) {
  let d = parseIso(anchorDate.value)
  if (viewMode.value === '1week') {
    d.setDate(d.getDate() + delta * 7)
  } else if (viewMode.value === '2week') {
    d.setDate(d.getDate() + delta * 14)
  } else {
    d = addMonths(d, delta)
  }
  anchorDate.value = toIso(d)
  return loadVisibleRangeData()
}

async function handleToggleBadge(entry) {
  const order = ['home', 'out', 'away']
  const nextStatus = order[(order.indexOf(entry.status) + 1) % order.length]
  await apiFetch('/api/attendance', {
    method: 'PUT',
    body: JSON.stringify({
      start_date: entry.date,
      meal_types: [entry.meal_type],
      mealie_user_id: entry.mealie_user_id,
      status: nextStatus,
    }),
  })
  await loadVisibleRangeData()
  if (entry.date === selectedDate.value) {
    await loadDayDetails()
  }
}

async function handleRangeSet(payload) {
  try {
    const ranges = []
    if (Array.isArray(payload.dates) && payload.dates.length > 0) {
      // Group consecutive dates into minimal ranges
      const sorted = [...payload.dates].sort()
      let rStart = sorted[0]
      let rPrev = sorted[0]
      for (let i = 1; i < sorted.length; i++) {
        const prevD = parseIso(rPrev)
        prevD.setDate(prevD.getDate() + 1)
        if (toIso(prevD) === sorted[i]) {
          rPrev = sorted[i]
        } else {
          ranges.push([rStart, rPrev])
          rStart = sorted[i]
          rPrev = sorted[i]
        }
      }
      ranges.push([rStart, rPrev])
    } else {
      ranges.push([payload.start_date, payload.end_date])
    }

    // One group for every request below, so Undo reverts the whole change
    const undoGroup = Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, '0')).join('')
    for (const uid of payload.user_ids) {
      for (const [sDate, eDate] of ranges) {
        await apiFetch('/api/attendance', {
          method: 'PUT',
          body: JSON.stringify({
            start_date: sDate,
            end_date: eDate,
            meal_types: payload.meal_types,
            mealie_user_id: uid,
            status: payload.status,
            undo_group: undoGroup,
          }),
        })
      }
    }
    const label = Array.isArray(payload.dates) && payload.dates.length > 1
      ? `Updated ${payload.dates.length} selected days`
      : `Updated ${payload.start_date} to ${payload.end_date}`
    notify(label)
  } catch (err) {
    notifyError(new Error(`Bulk update failed: ${err.message}`))
    if (!authenticated.value) return
  }
  // Also after a failure: some of the days may have been changed before it
  await Promise.all([loadVisibleRangeData(), loadDayDetails()])
}

async function handleUndo() {
  const res = await apiFetch('/api/attendance/undo', { method: 'POST' })
  if (res.reverted > 0) {
    notify(`Reverted ${res.reverted} attendance entry(s)`)
    await loadVisibleRangeData()
    await loadDayDetails()
  } else {
    notify('Nothing to undo')
  }
}

/** Runs an action and tells the component whether it worked, so it can say "Saved" or put back what
 * it was showing. The refresh comes after that: if only it fails, the action still counts as done. */
async function reporting(onDone, action, refresh) {
  let ok = false
  try {
    await action()
    ok = true
  } catch (err) {
    notifyError(err)
  }
  onDone?.(ok)
  if (ok) await refresh?.()
}

async function saveDayNote(dateIso, noteText) {
  let res
  try {
    res = await apiFetch(`/api/day-notes/${dateIso}`, {
      method: 'PUT',
      body: JSON.stringify({ note: noteText }),
    })
  } catch (err) {
    // Another day may be showing by now, so say which note it was
    const day = parseIso(dateIso).toLocaleDateString('en-US', { month: 'short', day: 'numeric' })
    throw new ApiError(err.status, `The note for ${day} wasn't saved: ${err.message}`)
  }
  lastNoteSave[dateIso] = ++noteSaves
  if (res.note) {
    dayNotes[dateIso] = res.note
  } else {
    delete dayNotes[dateIso]
  }
}

const handleSaveDayNote = (dateIso, noteText, onDone) => reporting(onDone, () => saveDayNote(dateIso, noteText))

async function handleUpdateContext(payload) {
  const updated = await apiFetch('/api/context', {
    method: 'PUT',
    body: JSON.stringify(payload),
  })
  contexts[`${payload.date}:${payload.meal_type}`] = updated
  await loadDayDetails()
}

async function openDayModal(dateIso) {
  selectedDate.value = dateIso
  await Promise.all(
    ['breakfast', 'lunch', 'dinner'].map(async (mtype) => {
      const c = await apiFetch(`/api/context?date=${dateIso}&meal_type=${mtype}`)
      contexts[`${dateIso}:${mtype}`] = c
    })
  )
  dayModalDate.value = dateIso
}

const modalDayContexts = computed(() => {
  if (!dayModalDate.value) return {}
  return {
    breakfast: contexts[`${dayModalDate.value}:breakfast`],
    lunch: contexts[`${dayModalDate.value}:lunch`],
    dinner: contexts[`${dayModalDate.value}:dinner`],
  }
})

async function handleModalToggleMealPlanned(mtype, isPlanned, onDone) {
  const d = dayModalDate.value
  await reporting(onDone, () => setMealPlanned(d, mtype, isPlanned), async () => {
    if (d === selectedDate.value && mtype === mealType.value) {
      await loadDayDetails()
    }
  })
}

async function setMealPlanned(d, mtype, isPlanned) {
  const updated = await apiFetch('/api/context', {
    method: 'PUT',
    body: JSON.stringify({
      date: d,
      meal_type: mtype,
      is_planned: isPlanned,
    }),
  })
  contexts[`${d}:${mtype}`] = updated
}

async function handleModalToggleUserAttending(mtype, userId, attending, onDone) {
  const d = dayModalDate.value
  const save = () =>
    apiFetch('/api/attendance', {
      method: 'PUT',
      body: JSON.stringify({
        start_date: d,
        meal_types: [mtype],
        mealie_user_id: userId,
        status: attending ? 'home' : 'out',
      }),
    })
  await reporting(onDone, save, async () => {
    await loadVisibleRangeData()
    if (d === selectedDate.value && mtype === mealType.value) {
      await loadDayDetails()
    }
  })
}

async function handleToggleRecipeLeftover(item) {
  await apiFetch(`/api/recipes/${item.mealie_recipe_id}/meta`, {
    method: 'PUT',
    body: JSON.stringify({
      leftover_yield: !item.leftover_yield,
    }),
  })
  notify(
    !item.leftover_yield
      ? `Marked "${item.name}" as Makes Extra`
      : `Removed Makes Extra from "${item.name}"`
  )
  await loadDayDetails()
}

async function handleHideRecipe(item) {
  await apiFetch(`/api/recipes/${item.mealie_recipe_id}/hidden`, {
    method: 'PUT',
    body: JSON.stringify({ hidden: true }),
  })
  notify(`Hidden "${item.name}" from planner suggestions (restore anytime in Configure)`)
  await Promise.all([loadDayDetails(), loadHiddenRecipes()])
}

async function handleUnhideRecipe(item) {
  await apiFetch(`/api/recipes/${item.mealie_recipe_id}/hidden`, {
    method: 'PUT',
    body: JSON.stringify({ hidden: false }),
  })
  notify(`Restored "${item.name}" to planner suggestions`)
  await Promise.all([loadDayDetails(), loadHiddenRecipes()])
}

async function handleRateRecipe(recipeId, score) {
  await apiFetch(`/api/ratings/${recipeId}`, {
    method: 'PUT',
    body: JSON.stringify({ score }),
  })
  myRatings[recipeId] = score
  await loadDayDetails()
}

async function handleSaveReview({ recipeId, score, note, onDone }) {
  await reporting(onDone, async () => {
    await apiFetch(`/api/ratings/${recipeId}`, {
      method: 'PUT',
      body: JSON.stringify({ score, note }),
    })
    myRatings[recipeId] = score
    if (note !== undefined) myNotes[recipeId] = note.trim()
    notify('Saved rating & note!')
  })
  await loadDayDetails()
}

async function handleRemovePlanned(entry) {
  await apiFetch(`/api/plan/${entry.id}`, { method: 'DELETE' })
  notify(`Removed "${entry.name}" from Mealie`)
  await loadVisibleRangeData()
}

async function handleReplacePlanned(oldEntry, newItem) {
  planningRecipeId.value = newItem.mealie_recipe_id || '__custom__'
  let added = false
  try {
    // Add the new meal first: if that fails, the old one is still there
    await apiFetch('/api/plan', {
      method: 'POST',
      body: JSON.stringify({
        date: selectedDate.value,
        meal_type: mealType.value,
        mealie_recipe_id: newItem.mealie_recipe_id || null,
        title: newItem.name,
      }),
    })
    added = true
    await apiFetch(`/api/plan/${oldEntry.id}`, { method: 'DELETE' })
    notify(`Replaced "${oldEntry.name}" with "${newItem.name}"`)
  } catch (err) {
    notify(
      added
        ? `Added "${newItem.name}", but "${oldEntry.name}" couldn't be removed: ${err.message}`
        : `"${oldEntry.name}" was kept: ${err.message}`,
      true
    )
  } finally {
    planningRecipeId.value = null
  }
  if (added && authenticated.value) await loadVisibleRangeData()
}

async function handleRecipeImported(recipe, refreshed) {
  notify(
    `Imported "${recipe.name}" into Mealie!` + (refreshed ? '' : ' It will show up here within about 15 minutes.')
  )
  await loadDayDetails()
}

const handleCreateFamilyEvent = (payload, onDone) =>
  reporting(onDone, () => createFamilyEvent(payload), loadVisibleRangeData)

async function createFamilyEvent(payload) {
  await apiFetch('/api/family-events', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
  notify(`Added annual family date: ${payload.label}`)
}

async function handleDeleteFamilyEvent(eventId) {
  await apiFetch(`/api/family-events/${eventId}`, { method: 'DELETE' })
  notify('Removed family date')
  await loadVisibleRangeData()
}

async function handlePlanRecipe(item) {
  planningRecipeId.value = item.mealie_recipe_id || '__custom__'
  try {
    await apiFetch('/api/plan', {
      method: 'POST',
      body: JSON.stringify({
        date: selectedDate.value,
        meal_type: mealType.value,
        mealie_recipe_id: item.mealie_recipe_id || null,
        title: item.name,
      }),
    })
    mealieUnavailable.value = false
    notify(`Added "${item.name}" to Mealie's meal plan!`)
    await loadVisibleRangeData()
  } catch (err) {
    if (err.status === 503) mealieUnavailable.value = true
    notifyError(err)
  } finally {
    planningRecipeId.value = null
  }
}

async function handleSyncNow() {
  syncing.value = true
  try {
    const res = await apiFetch('/api/sync', { method: 'POST' })
    mealieUnavailable.value = false
    notify(`Synced ${res.synced_total} recipes from Mealie`)
    await loadInitialData()
  } catch (err) {
    if (err.status === 503) mealieUnavailable.value = true
    notifyError(err)
  } finally {
    syncing.value = false
  }
}

const reloadAfterRuleChange = () => Promise.all([loadRules(), loadVisibleRangeData(), loadDayDetails()])

const handleCreateRule = (payload, onDone) => reporting(onDone, () => createRule(payload), reloadAfterRuleChange)

async function createRule(payload) {
  let added = 0
  try {
    for (const uid of payload.user_ids) {
      await apiFetch('/api/rules', {
        method: 'POST',
        body: JSON.stringify({
          mealie_user_id: uid,
          weekday: payload.weekday,
          meal_type: payload.meal_type,
          status: payload.status,
          start_date: payload.start_date,
          end_date: payload.end_date,
          label: payload.label,
        }),
      })
      added += 1
    }
  } catch (err) {
    if (!added) throw err
    reloadAfterRuleChange().catch(() => {}) // the error below matters more
    throw new Error(`Added the rule for ${added} of ${payload.user_ids.length} people, then it failed: ${err.message}`)
  }
}

async function handleDeleteRule(ruleId) {
  await apiFetch(`/api/rules/${ruleId}`, { method: 'DELETE' })
  await reloadAfterRuleChange()
}

async function handleAddException(ruleId, dateStr) {
  await apiFetch(`/api/rules/${ruleId}/exceptions`, {
    method: 'POST',
    body: JSON.stringify({ date: dateStr }),
  })
  await reloadAfterRuleChange()
}

const handleUpdateMember = (memberId, payload, onDone) =>
  reporting(
    onDone,
    () => apiFetch(`/api/household/${memberId}`, { method: 'PUT', body: JSON.stringify(payload) }),
    loadInitialData
  )

const handleUpdatePreferences = (payload, onDone) => reporting(onDone, () => updatePreferences(payload))

async function updatePreferences(payload) {
  const updated = await apiFetch('/api/profile', { method: 'PUT', body: JSON.stringify(payload) })
  weekStartDay.value = updated.week_start_day
  viewMode.value = updated.calendar_view
  if (updated.default_view) {
    appMode.value = updated.default_view
  }
  if (currentUser.value) {
    currentUser.value.week_start_day = updated.week_start_day
    currentUser.value.calendar_view = updated.calendar_view
    currentUser.value.default_view = updated.default_view
  }
}

watch([selectedDate, mealType], () => {
  recipeSearchQuery.value = ''
  if (authenticated.value) return loadDayDetails()
})

function handleSignedOut() {
  if (authenticated.value) loginError.value = 'Your sign-in expired. Please sign in again.'
  authenticated.value = false
  forgetRatings()
}

onMounted(async () => {
  window.addEventListener(SIGNED_OUT_EVENT, handleSignedOut)
  try {
    await loadInitialData()
  } catch (err) {
    if (authenticated.value) notifyError(err)
    else if (err.status !== 401) loginError.value = err.message
  } finally {
    checkingSession.value = false
  }
})
</script>

<template>
  <div v-if="checkingSession" class="login-wrap">Loading...</div>

  <div v-else-if="!authenticated" class="login-wrap">
    <form class="login-card" @submit.prevent="handleLogin">
      <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px">
        <h1 style="margin: 0">Family Meal Planner</h1>
        <button type="button" style="padding: 4px 8px; font-size: 0.8rem" @click="toggleDarkMode" :title="darkMode ? 'Switch to light mode' : 'Switch to dark mode'">
          {{ darkMode ? '☀️ Light' : '🌙 Dark' }}
        </button>
      </div>
      <p>Sign in with your Mealie username and password.</p>
      <div v-if="loginError" class="error-msg">{{ loginError }}</div>
      <div class="field">
        <label>Username</label>
        <input v-model="loginForm.username" required autocomplete="username" />
      </div>
      <div class="field">
        <label>Password</label>
        <input v-model="loginForm.password" type="password" required autocomplete="current-password" />
      </div>
      <button class="primary" type="submit" style="width: 100%" :disabled="loggingIn">
        {{ loggingIn ? 'Signing in...' : 'Sign In' }}
      </button>
    </form>
  </div>

  <div v-else @click="showHeaderMenu = false">
    <div v-if="mealieUnavailable" class="banner-warn">
      Mealie is currently unreachable. Showing cached recipes; adding meals to Mealie is temporarily disabled.
    </div>
    <div
      v-if="toastMessage"
      class="toast"
      :class="{ error: toastIsError }"
      :role="toastIsError ? 'alert' : 'status'"
      title="Click to dismiss"
      @click="toastMessage = ''"
    >
      {{ toastMessage }}
    </div>

    <header class="topbar">
      <div class="brand">
        <span>🍽 Family Meal Planner</span>
        <span
          v-if="currentUser"
          class="diner-badge home"
          :style="{ backgroundColor: currentUser.color_code }"
        >
          {{ currentUser.initials }} · {{ currentUser.display_name }}
        </span>
        <div style="display: inline-flex; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; margin-left: 6px">
          <button
            type="button"
            style="border: none; border-radius: 0; padding: 5px 10px; font-size: 0.82rem"
            :style="appMode === 'planner' ? { background: '#2563eb', color: '#fff', fontWeight: '600' } : { background: 'transparent' }"
            @click="appMode = 'planner'"
          >
            Planner
          </button>
          <button
            type="button"
            style="border: none; border-left: 1px solid var(--border); border-radius: 0; padding: 5px 10px; font-size: 0.82rem"
            :style="appMode === 'ratings' ? { background: '#2563eb', color: '#fff', fontWeight: '600' } : { background: 'transparent' }"
            @click="appMode = 'ratings'"
          >
            ⭐ Ratings
          </button>
          <button
            type="button"
            style="border: none; border-left: 1px solid var(--border); border-radius: 0; padding: 5px 10px; font-size: 0.82rem"
            :style="appMode === 'shopping' ? { background: '#2563eb', color: '#fff', fontWeight: '600' } : { background: 'transparent' }"
            @click="appMode = 'shopping'"
          >
            🛒 Shopping List{{ shoppingRemainingCount ? ` (${shoppingRemainingCount})` : '' }}
          </button>
        </div>
      </div>

      <div class="nav-actions">
        <button type="button" @click="toggleDarkMode">
          {{ darkMode ? '☀️ Light' : '🌙 Dark' }}
        </button>
        <a :href="mealiePublicUrl" target="_blank" rel="noopener">
          <button type="button">Open Mealie</button>
        </a>
        <button type="button" class="primary" @click="showWeekModal = true">Plan Week</button>

        <div style="position: relative; display: inline-block">
          <button
            type="button"
            aria-haspopup="true"
            :aria-expanded="showHeaderMenu"
            @click.stop="showHeaderMenu = !showHeaderMenu"
          >
            ☰ Menu ▾
          </button>
          <div
            v-if="showHeaderMenu"
            style="
              position: absolute;
              right: 0;
              top: calc(100% + 6px);
              min-width: 185px;
              background: var(--card, #fff);
              border: 1px solid var(--border);
              border-radius: 10px;
              box-shadow: 0 10px 25px rgba(15, 23, 42, 0.16);
              padding: 6px;
              display: flex;
              flex-direction: column;
              gap: 4px;
              z-index: 60;
            "
            @click.stop
          >
            <button
              type="button"
              :disabled="syncing"
              style="text-align: left; width: 100%; border: none; background: transparent"
              @click="showHeaderMenu = false; handleSyncNow()"
            >
              🔄 {{ syncing ? 'Syncing...' : 'Sync Recipes' }}
            </button>
            <button
              type="button"
              style="text-align: left; width: 100%; border: none; background: transparent"
              @click="showHeaderMenu = false; showIngestModal = true"
            >
              ✨ AI Import
            </button>
            <button
              type="button"
              style="text-align: left; width: 100%; border: none; background: transparent"
              @click="showHeaderMenu = false; showRulesModal = true"
            >
              ⚙️ Configure
            </button>
            <hr style="border: none; border-top: 1px solid var(--border); margin: 2px 0" />
            <button
              type="button"
              style="text-align: left; width: 100%; border: none; background: transparent; color: var(--danger, #dc2626)"
              @click="showHeaderMenu = false; handleLogout()"
            >
              🚪 Sign Out
            </button>
          </div>
        </div>
      </div>
    </header>

    <HenleyReviewView
      v-if="appMode === 'ratings'"
      :anchor-date="anchorDate"
      :view-mode="viewMode"
      :week-start-day="weekStartDay"
      :meal-type="henleyMealFilter"
      :selected-date="selectedDate"
      :planned-meals="plannedMeals"
      :ratings-loaded="ratingsLoaded"
      :ratings-error="recsError"
      :my-ratings="myRatings"
        :family-notes="familyNotes"
      :my-notes="myNotes"
      :mealie-public-url="mealiePublicUrl"
      @update:meal-type="henleyMealFilter = $event"
      @update:view-mode="async (m) => { viewMode = m; await handleUpdatePreferences({ calendar_view: m }) }"
      @navigate="navigateCalendar"
      @select-date="selectedDate = $event"
      @save-review="handleSaveReview"
      @retry="loadDayDetails()"
    />

    <ShoppingListView
      v-else-if="appMode === 'shopping'"
      :api-fetch="apiFetch"
      :notify="notify"
      @updated-count="shoppingRemainingCount = $event"
    />

    <main v-else class="workspace">
      <CalendarView
        :anchor-date="anchorDate"
        v-model:view-mode="viewMode"
        :week-start-day="weekStartDay"
        v-model:meal-type="mealType"
        :selected-date="selectedDate"
        :attendance="attendance"
        :household="household"
        :contexts="contexts"
        :day-notes="dayNotes"
        :planned-meals="plannedMeals"
        :holidays="holidaysList"
        :undo-available="true"
        @navigate="navigateCalendar"
        @select-date="selectedDate = $event"
        @open-day-modal="openDayModal"
        @toggle-badge="handleToggleBadge"
        @range-set="handleRangeSet"
        @undo="handleUndo"
      />

      <DayPanel
        :selected-date="selectedDate"
        :meal-type="mealType"
        :recommendations="recommendations"
        :planned-meals="plannedMeals.filter(m => m.date === selectedDate && m.meal_type === mealType)"
        :day-attendance="attendance.filter(a => a.date === selectedDate && a.meal_type === mealType)"
        :my-ratings="myRatings"
        :family-notes="familyNotes"
        :context="contexts[`${selectedDate}:${mealType}`]"
        :day-note="dayNotes[selectedDate] || ''"
        :mealie-public-url="mealiePublicUrl"
        :loading="loadingRecs"
        :load-error="recsError"
        :planning-recipe-id="planningRecipeId"
        :search-query="recipeSearchQuery"
        :categories="recipeCategories"
        :selected-category="selectedCategory"
        @search-recipes="(q) => loadDayDetails(false, q, null)"
        @select-category="(cat) => loadDayDetails(false, null, cat)"
        @update-context="handleUpdateContext"
        @save-day-note="handleSaveDayNote"
        @rate-recipe="handleRateRecipe"
        @hide-recipe="handleHideRecipe"
        @toggle-recipe-leftover="handleToggleRecipeLeftover"
        @plan-recipe="handlePlanRecipe"
        @remove-planned="handleRemovePlanned"
        @replace-planned="handleReplacePlanned"
        @show-vetoed="loadDayDetails(true)"
        @retry="loadDayDetails()"
        @open-day-modal="openDayModal"
      />
    </main>

    <DayMealsModal
      v-if="dayModalDate"
      :date="dayModalDate"
      :household="household"
      :attendance="attendance"
      :day-contexts="modalDayContexts"
      :day-note="dayNotes[dayModalDate] || ''"
      @close="dayModalDate = null"
      @toggle-meal-planned="handleModalToggleMealPlanned"
      @toggle-user-attending="handleModalToggleUserAttending"
      @save-day-note="handleSaveDayNote"
    />


    <WeekPlanModal
      v-if="showWeekModal"
      :anchor-date="selectedDate"
      :week-start-day="weekStartDay"
      :meal-type="mealType"
      @close="showWeekModal = false"
      @changed="loadVisibleRangeData"
      @planned="async (n) => { notify(`Added ${n} meal(s) to Mealie's weekly plan!`); await loadVisibleRangeData() }"
    />

    <IngestModal
      v-if="showIngestModal"
      @close="showIngestModal = false"
      @imported="handleRecipeImported"
    />

    <RulesModal
      v-if="showRulesModal"
      :rules="rules"
      :hidden-recipes="hiddenRecipes"
      :family-events="familyEvents"
      :household="household"
      :current-user="currentUser"
      @close="showRulesModal = false"
      @create-rule="handleCreateRule"
      @create-family-event="handleCreateFamilyEvent"
      @delete-family-event="handleDeleteFamilyEvent"
      @delete-rule="handleDeleteRule"
      @add-exception="handleAddException"
      @update-member="handleUpdateMember"
      @update-preferences="handleUpdatePreferences"
      @unhide-recipe="handleUnhideRecipe"
    />
  </div>
</template>
