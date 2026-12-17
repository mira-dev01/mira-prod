// LOCAL DESIGN PREVIEW ONLY. Active only under `next dev` with
// NEXT_PUBLIC_UI_PREVIEW=1 (compiled out of production builds even if the
// variable were set). Lets the dashboard render on localhost, where Clerk
// cannot sign in, using the sample data below instead of the real API.
// Everything here is invented sample data for HushStays-style content.

import { ApiError } from "@/lib/api";

export const UI_PREVIEW = process.env.NODE_ENV !== "production" && process.env.NEXT_PUBLIC_UI_PREVIEW === "1";

const labels = { hot: "Hot", warm: "Warm", cold: "Cold", not_qualified: "Not qualified" };

const preferences = {
  transfer_number_mode: "single",
  call_summary_email: true,
  escalation_email: true,
  call_summary_subject: null,
  call_summary_body: null,
  stay_request_handling: "whatsapp",
  connect_request_handling: "live_transfer",
  busy_call_alert: true,
  guest_calling_alert: true,
  guest_reply_alert: true,
  lead_labels: labels,
};

const me = {
  id: "preview-user",
  email: "hello@hushstays.dev",
  name: "HushStays",
  phone: null,
  tier: "tier_1",
  status: "active",
  lead_exophone: "01141185313",
  twilio_lead_number: null,
  business_name: "HushStays",
  airbnb_host_status: null,
  property_count_estimate: 19,
  timezone: "Asia/Kolkata",
  terms_accepted_at: "2026-10-01T00:00:00Z",
  agent_first_message: null,
  agent_persona: null,
  agent_escalation_phrase: null,
  agent_handoff_phrase: null,
  agent_voice_gender: "female",
  notification_email: "ishank@hushstays.com",
  host_call_hours_enabled: false,
  host_call_hours_start: "09:00",
  host_call_hours_end: "21:00",
  host_call_hours_timezone: "Asia/Kolkata",
  discount_policy_text: null,
  negotiation_allowed: true,
  max_discount_percent_override: null,
  allow_pets: null,
  allow_early_checkin: null,
  photo_url: null,
  banner_url: null,
  notification_preferences: preferences,
  is_internal_org: true,
  interests: [],
};

type CapOverride = Partial<Record<string, unknown>>;
function cap(id: string, name: string, group: string, description: string, over: CapOverride = {}) {
  return {
    id, name, description, benefit: description, group,
    activation: "preference", enforcement: "advisory", selectable: true, available: true,
    enabled: true, state: "ready", setup_state: "complete", live_in_backend: true,
    requirements: [], missing_dependencies: [], integrations: [],
    can_enable: true, enable_blocked_reason: null, can_disable: true, disable_blocked_reason: null,
    effect: description, on_effect: "Mira uses this for your guests.", off_effect: "Mira skips this; your data is kept.",
    routes: [], onboarding_setup: null, config: {}, updated_at: null,
    ...over,
  };
}

const setupReq = (label: string, action: string, route: string) => [
  { id: label, label, hard: true, met: false, action_label: action, action_route: route },
];

const capabilities = {
  groups: [
    { id: "calls", name: "Guest calls & reception", description: "How Mira answers and routes guest calls." },
    { id: "bookings", name: "Bookings & pricing", description: "Availability, quotes and discounts." },
    { id: "ops", name: "Operations", description: "Guests, technicians and records." },
  ],
  capabilities: [
    cap("guest_support", "Guest Support voice agent", "calls", "Answers existing guests about their stay.", {
      enforcement: "always_on", selectable: false, state: "needs_setup", setup_state: "not_started",
      requirements: setupReq("A guest phone number assigned to a property", "Assign a number", "/dashboard/properties"),
    }),
    cap("lead_agent", "Portfolio Lead Agent", "calls", "Answers booking enquiries across your portfolio.", {
      can_disable: false, disable_blocked_reason: "Mira is still answering calls on your call intake number. Clear that number in Settings first -- turning this off here alone would not stop those calls.",
    }),
    cap("busy_recovery", "Busy-call recovery", "calls", "Follows up on guests who called while Mira was busy.", { enforcement: "always_on", selectable: false }),
    cap("host_handoff", "Host handoff & call transfer", "calls", "Hands live calls to you when a guest asks for you.", { enforcement: "always_on", selectable: false }),
    cap("quotes", "Price quotes", "bookings", "Gives guests a price for their dates.", { enforcement: "always_on", selectable: false }),
    cap("payments", "Online payments", "bookings", "Sends payment links and holds dates.", {
      state: "unavailable", requirements: setupReq("Your Razorpay account connected", "Connect Razorpay", "/dashboard/settings?tab=billing"),
    }),
    cap("negotiation", "Discount negotiation", "bookings", "Negotiates within the limits you set.", { state: "ready" }),
    cap("airbnb_pricing", "Live Airbnb pricing", "bookings", "Quotes today's Airbnb rate.", { enabled: false, state: "available", setup_state: "not_started" }),
    cap("calendar_sync", "Calendar sync", "ops", "Keeps availability in step with your iCal links.", {
      state: "needs_setup", setup_state: "not_started", requirements: setupReq("An iCal link on at least one property", "Add an iCal link", "/dashboard/properties"),
    }),
  ],
};

const billing = {
  encryption_ready: true,
  razorpay: { connected: false, key_id: null, mode: null, verified_at: null },
  templates: {
    payment_request: { label: "Payment request message", text: "Hi {guest_name}, pay here to confirm your stay: {link}", is_default: true, draft: null },
    payment_success: { label: "Payment received message", text: "Thank you {guest_name}, your stay is confirmed.", is_default: true, draft: null },
  },
  defaults: { payment_request: "Hi {guest_name}, pay here to confirm your stay: {link}", payment_success: "Thank you {guest_name}, your stay is confirmed." },
  placeholders: [{ name: "{guest_name}", help: "The guest's name" }, { name: "{link}", help: "The payment link" }],
  notify_host_on_payment: true,
  capability_enabled: true,
};

const photo = (c1: string, c2: string) =>
  "data:image/svg+xml;utf8," +
  encodeURIComponent(
    `<svg xmlns="http://www.w3.org/2000/svg" width="640" height="420"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="${c1}"/><stop offset="1" stop-color="${c2}"/></linearGradient></defs><rect width="640" height="420" fill="url(#g)"/></svg>`
  );
const propertyPhotos = [
  [photo("#8a9a6b", "#d8cfae"), photo("#b8896a", "#e9dcc3"), photo("#6f8091", "#cbd5d9")],
  [photo("#a07f62", "#e6d7bd")],
  [],
];
const properties = ["Hunzuru Wabi Sabi Villa near Manali", "The Slow-life Cottage & Bonnfire near Kasol", "Woodhouse Farm"].map((name, i) => ({
  id: `preview-prop-${i}`, user_id: "preview-user", name, display_name: name, city: ["Pangan", "Jari", "Nainital"][i],
  exophone: i === 0 ? "+918041234567" : null, base_price: [30000, 14500, 22000][i], ical_url: i === 0 ? "https://www.airbnb.com/calendar/ical/123.ics" : null,
  usp: i === 0 ? "Glass-walled villa above the Beas with a private deck and fire pit" : null,
  house_rules: i === 0 ? "No loud music after 10 pm. Pets on request. Government ID at check-in." : null,
  neighborhood_info: i === 0 ? "10 min walk to the river. Cafes in Old Manali (15 min). Cab to the airport about 2 hours." : null,
  faq: [], amenities: i === 0 ? ["WiFi", "Fire pit", "Kitchen", "Parking"] : [], photos: propertyPhotos[i],
  seasonal_notes: i === 0 ? [{ note: "Extra heater provided.", start_month: 11, end_month: 2 }] : [],
  check_in_time: "14:00", check_out_time: "11:00", max_guests: [10, 6, 12][i], minimum_nights: i === 0 ? 2 : 1,
  saturday_minimum_stay_enabled: i === 0, room_rental_enabled: i === 1, room_base_price: i === 1 ? 4500 : null,
  rentable_room_count: i === 1 ? 3 : null, room_max_guests: i === 1 ? 2 : null, room_details: null, room_ical_url: null,
  airbnb_listing_id: null, smart_price_estimate: null, smart_price_sample_size: 0, smart_price_updated_at: null,
  exact_airbnb_pricing: i === 0, is_premium: i === 0, weekend_rate_enabled: i === 1, weekend_price: i === 1 ? 18000 : null, host_transfer_phone: null,
  call_handling_mode: "MIRA", call_handling_schedule_start: null, call_handling_schedule_end: null,
  timezone: "Asia/Kolkata", created_at: "2026-10-01T00:00:00Z",
}));

const technicians = [
  { id: "t1", property_id: "preview-prop-0", name: "Rakesh Thakur", specialty: "plumbing", phone: "+919800000001", rating: 4.5, created_at: "2026-10-02T00:00:00Z" },
  { id: "t2", property_id: "preview-prop-1", name: "Sunil Negi", specialty: "electrical", phone: "+919800000002", rating: 4.0, created_at: "2026-10-05T00:00:00Z" },
];

const overviewWidgets = {
  widgets: [
    { id: "snapshot", name: "Portfolio snapshot", description: "Calls, leads and bookings at a glance.", capabilities: [], sizes: ["full"], size: "full", hidden: false, hideable: true, default_visible: true, available: true, section: "summary", unavailable_reason: null },
    { id: "live", name: "Live requests", description: "Guests waiting on you right now.", capabilities: [], sizes: ["half", "full"], size: "half", hidden: false, hideable: true, default_visible: true, available: true, section: "live", unavailable_reason: null },
    { id: "calls", name: "Recent calls", description: "The latest calls Mira took.", capabilities: [], sizes: ["half", "full"], size: "half", hidden: false, hideable: true, default_visible: true, available: true, section: "details", unavailable_reason: null },
  ],
  revision: 1, is_default: true, updated_at: null,
};

const onboarding = {
  status: "completed", source: "legacy", current_step: "review", completed_steps: [],
  selected_capabilities: [], completed_at: "2026-10-01T00:00:00Z", selection_notes: [],
};

const notificationSettings = {
  preferences,
  placeholders: ["guest_name", "guest_phone", "property_name", "lead_label", "call_summary", "call_time", "call_duration", "dashboard_link"],
  default_subject: "[{lead_label}] Call summary: {property_name}",
  default_body: "Guest {guest_name} called about {property_name}.",
};

const nav = (id: string, label: string, placement = "movable") => ({
  id, label, href: id === "overview" ? "/dashboard" : `/dashboard/${id}`, placement, hideable: placement === "movable",
  available: true, hidden: false, capabilities: [], unavailable_reason: null,
});
const navigation = {
  items: [
    nav("overview", "Overview", "pinned_top"), nav("analytics", "Analytics"), nav("properties", "Properties"), nav("agent", "Agent"),
    nav("pricing", "Pricing"), nav("calendar", "Calendar"), nav("calls", "Calls"), nav("leads", "Leads"), nav("guests", "Guests"),
    nav("faq", "FAQ"), nav("settings", "Settings", "pinned_bottom"),
  ],
  revision: 1, is_default: true, updated_at: null,
};

const now = Date.now();
const ago = (h: number) => new Date(now - h * 3600_000).toISOString();

const overview = {
  start_date: "2026-10-10", end_date: "2026-11-09", has_properties: true,
  portfolio: {
    occupancy: 0.42, revenue: 684000, adr: 14200, revpar: 5964, upcoming_revenue: 392000, booked_nights: 241, available_nights: 574,
    completeness: { bookings_total: 14, bookings_priced: 11, is_complete: false },
    upcoming_completeness: { bookings_total: 9, bookings_priced: 9, is_complete: true },
    booked_value: 428000,
    booked_completeness: { bookings_total: 7, bookings_priced: 7, is_complete: true },
    currency: "INR",
  },
  funnel: [
    { key: "all_conversations", label: "All conversations", value: 62, unit: "conversations", rate_from_previous: null },
    { key: "booking_related", label: "Booking-related conversations", value: 48, unit: "conversations", rate_from_previous: 0.77 },
    { key: "qualified_leads", label: "Qualified leads", value: 23, unit: "guests", rate_from_previous: 0.48 },
    { key: "hot_leads", label: "Hot / very hot leads", value: 9, unit: "guests", rate_from_previous: 0.39 },
    { key: "booking_intent", label: "Booking intent", value: 6, unit: "guests", rate_from_previous: 0.67 },
    { key: "converted", label: "Converted bookings", value: 3, unit: "guests", rate_from_previous: 0.5 },
  ],
  opportunities: { booking_opportunities: 23, high_intent: 6, booking_intent: 4 },
  mira_attributed_bookings: 3,
  activity: { total_calls: 87, completed_calls: 74, qualified_calls: 31, escalated_calls: 5, answer_rate: 0.93 },
  attention: { price_confirmations: 3, attribution_confirmations: 1, high_intent_unconverted: { count: 4, potential_value: 186000, valued_count: 3 } },
};

function lead(id: string, over: Record<string, unknown>) {
  return {
    id, user_id: "preview-user", call_session_id: `call-${id}`, guest_name: null, phone: null, email: null, check_in: null, check_out: null,
    num_guests: null, purpose_of_stay: null, budget: null, preferred_location: null, properties_discussed: [], questions_asked: [],
    support_requests: [], lead_temperature: "warm", lead_source: "phone", entry_channel: "phone_call", recovery_reason: null,
    conversation_summary: null, next_follow_up: null, escalated: false, transferred_to_host: false, status: "open", occasion: null,
    created_at: ago(30), updated_at: ago(6), urgency: null, ...over,
  };
}
const leads = [
  lead("l1", { guest_name: "Aarav Mehta", phone: "+919811100001", check_in: "2026-11-15", check_out: "2026-11-20", num_guests: 5, properties_discussed: ["Hunzuru Wabi Sabi near Manali"], lead_temperature: "hot", escalated: true, urgency: "high", conversation_summary: "Group of five wants Manali 15–20 Nov and asked for a call back about the villa rate.", updated_at: ago(1) }),
  lead("l2", { guest_name: "Priya Nair", phone: "+919811100002", check_in: "2026-12-24", check_out: "2026-12-28", num_guests: 8, properties_discussed: ["Woodhouse Farm"], lead_temperature: "hot", escalated: true, urgency: "medium", conversation_summary: "Family trip for Christmas, wants to confirm the extra-bed charge.", updated_at: ago(3) }),
  lead("l3", { guest_name: "Rohan Gupta", phone: "+919811100003", properties_discussed: ["The Slow-life Cottage & Bonnfire near Kasol"], lead_temperature: "warm", status: "contacted", updated_at: ago(9) }),
  lead("l4", { guest_name: "Sana Khan", phone: "+919811100004", check_in: "2026-11-30", check_out: "2026-12-02", num_guests: 4, properties_discussed: ["Jungle House Jaipur"], lead_temperature: "hot", status: "booked", updated_at: ago(20) }),
  lead("l5", { guest_name: "Vikram Rao", phone: "+919811100005", lead_temperature: "cold", status: "closed", updated_at: ago(70) }),
  lead("l6", { guest_name: "Meera Iyer", phone: "+919811100006", recovery_reason: "BUSY_CALL", lead_temperature: "warm", properties_discussed: ["Vayu: A Tranquil Himalayan Home"], conversation_summary: "Called while the line was busy; WhatsApp follow-up sent, asked about Mukteshwar in January.", updated_at: ago(2) }),
];
const calls = [
  { id: "c1", exotel_call_id: "x1", property_id: null, guest_profile_id: null, caller_number: "+919811100001", guest_name: "Aarav Mehta", guest_phone: "+919811100001", duration_minutes: 6.4, recording_url: null, transcript: null, ai_summary: null, status: "completed", urgency: "high", call_type: "BOOKING_LEAD", classification_confidence: 0.9, classification_reason: null, revenue_attributed: 0, started_at: ago(1), ended_at: ago(1), created_at: ago(1) },
  { id: "c2", exotel_call_id: "x2", property_id: null, guest_profile_id: null, caller_number: "+919811100002", guest_name: "Priya Nair", guest_phone: "+919811100002", duration_minutes: 4.1, recording_url: null, transcript: null, ai_summary: null, status: "completed", urgency: null, call_type: "BOOKING_LEAD", classification_confidence: 0.9, classification_reason: null, revenue_attributed: 0, started_at: ago(3), ended_at: ago(3), created_at: ago(3) },
  { id: "c3", exotel_call_id: "x3", property_id: null, guest_profile_id: null, caller_number: "+919811100009", guest_name: null, guest_phone: "+919811100009", duration_minutes: 0.4, recording_url: null, transcript: null, ai_summary: null, status: "completed", urgency: null, call_type: "JUNK", classification_confidence: 0.9, classification_reason: null, revenue_attributed: 0, started_at: ago(5), ended_at: ago(5), created_at: ago(5) },
  { id: "c91", exotel_call_id: "x91", property_id: null, guest_profile_id: null, caller_number: "+919811100077", guest_name: null, guest_phone: "+919811100077", duration_minutes: null, recording_url: null, transcript: null, ai_summary: null, status: "failed", urgency: null, call_type: "MISSED_AGENT_BUSY", classification_confidence: 1, classification_reason: null, revenue_attributed: 0, started_at: ago(6), ended_at: ago(6), created_at: ago(6) },
  { id: "c92", exotel_call_id: "x92", property_id: null, guest_profile_id: null, caller_number: "+919811100078", guest_name: null, guest_phone: "+919811100078", duration_minutes: null, recording_url: null, transcript: null, ai_summary: null, status: "failed", urgency: null, call_type: "MISSED_SYSTEM_FAILURE", classification_confidence: 1, classification_reason: null, revenue_attributed: 0, started_at: ago(6), ended_at: ago(6), created_at: ago(6) },
];
const faqGaps = [
  { sample_id: "g1", question: "Is there a bonfire we can book for a group?", count: 3, property_id: "preview-prop-1", last_asked_at: ago(8), suggested_faq_entry_id: null, suggested_answer: null, match_score: null, source: "search_miss" },
  { sample_id: "g2", question: "Do you allow pets at Woodhouse Farm?", count: 2, property_id: "preview-prop-2", last_asked_at: ago(30), suggested_faq_entry_id: null, suggested_answer: null, match_score: null, source: "guard_blocked" },
];
const faqEntries = [
  { id: "f1", user_id: "preview-user", property_id: "preview-prop-0", group_id: null, question: "Is breakfast included?", answer: "Breakfast is not included; the caretaker can cook on request for ₹400 a head.", category: "food", status: "verified", verified_by: "host", created_at: ago(500), updated_at: ago(500) },
  { id: "f2", user_id: "preview-user", property_id: "preview-prop-0", group_id: null, question: "How far is the nearest ATM?", answer: "About 4 km, in Old Manali.", category: "nearby", status: "verified", verified_by: "host", created_at: ago(400), updated_at: ago(400) },
  { id: "f3", user_id: "preview-user", property_id: null, group_id: null, question: "Is there Wi-Fi?", answer: "Yes, fibre Wi-Fi at every property; the password is on the fridge.", category: "wifi", status: "verified", verified_by: "host", created_at: ago(380), updated_at: ago(380) },
  { id: "f4", user_id: "preview-user", property_id: "preview-prop-1", group_id: null, question: "Is there parking?", answer: "Space for two cars inside the gate; more on the road outside.", category: "parking", status: "verified", verified_by: "host", created_at: ago(360), updated_at: ago(360) },
  { id: "f5", user_id: "preview-user", property_id: null, group_id: null, question: "What time is check-in?", answer: "From 2 pm. Early check-in is possible when the villa is free.", category: "Check-in", status: "verified", verified_by: "host", created_at: ago(340), updated_at: ago(340) },
  { id: "f6", user_id: "preview-user", property_id: null, group_id: null, question: "What time is check-out?", answer: "By 11 am.", category: "check-in", status: "verified", verified_by: "host", created_at: ago(320), updated_at: ago(320) },
  { id: "f7", user_id: "preview-user", property_id: "preview-prop-2", group_id: null, question: "Can we bring a dog?", answer: "Small dogs are fine with a ₹1,000 cleaning fee.", category: null, status: "pending", verified_by: null, created_at: ago(20), updated_at: ago(20) },
];

const policyItems = [
  { id: "po1", topic: "pets", title: "", text: "Small pets are welcome with prior notice; a ₹1,000 cleaning fee applies.", status: "active", property_id: null, property_name: null, source_document_id: null, source_filename: null, source_excerpt: null, review_notes: [], created_at: ago(900), updated_at: ago(900) },
  { id: "po2", topic: "parties", title: "", text: "Parties and loud music are not allowed after 10 pm.", status: "active", property_id: "preview-prop-0", property_name: "Hunzuru Wabi Sabi Villa near Manali", source_document_id: null, source_filename: null, source_excerpt: null, review_notes: [], created_at: ago(800), updated_at: ago(800) },
];
const pendingPolicy = { id: "po3", topic: "pets", title: "", text: "Pets are not allowed at Woodhouse Farm.", status: "draft", property_id: "preview-prop-2", property_name: "Woodhouse Farm", source_document_id: null, source_filename: "house-terms.pdf", source_excerpt: null, review_notes: [], created_at: ago(60), updated_at: ago(60) };
const policies = {
  rows: [
    { topic: "pets", label: "Pets", hint: "Whether pets are allowed and any fee", state: "everyone", override_count: 0, items: [policyItems[0]] },
    { topic: "parties", label: "Parties & events", hint: "Groups, music and quiet hours", state: "property_only", override_count: 1, items: [policyItems[1]] },
    { topic: "cancellation", label: "Cancellation", hint: "Refunds and changes", state: "unset", override_count: 0, items: [] },
  ],
  drafts: [pendingPolicy],
  documents: [],
  unmapped_policy_ids: [],
  properties: properties.map((pr, i) => ({ id: pr.id, name: pr.name, city: pr.city, pending_policy_ids: i === 2 ? ["po3"] : [], labels: i === 0 ? [{ key: "no_parties", label: "No parties" }, { key: "pets_ok", label: "Pets welcome" }] : [{ key: "pets_ok", label: "Pets welcome" }], policy_ids: i === 0 ? ["po1", "po2"] : ["po1"] })),
  topics: [{ key: "pets", label: "Pets", hint: "" }, { key: "parties", label: "Parties & events", hint: "" }, { key: "cancellation", label: "Cancellation", hint: "" }],
};

// `?policies=many` on the Properties page: a host with 45 properties, most with their own booking limits, to
// design the Policies tab at scale.
function manyPolicies() {
  const props = Array.from({ length: 45 }, (_, i) => ({ id: `many-${i}`, name: `Villa ${String.fromCharCode(65 + (i % 26))}${i >= 26 ? "2" : ""} ${["Spacez", "Luxury", "Garden", "Pool"][i % 4]}`, city: "Goa" }));
  const item = (id: string, topic: string, text: string, prop?: { id: string; name: string }) => ({
    id, topic, title: "", text, status: "active", property_id: prop?.id ?? null, property_name: prop?.name ?? null,
    source_document_id: null, source_filename: null, source_excerpt: null, review_notes: [], created_at: ago(900), updated_at: ago(900),
  });
  const checkIn = item("m-ci", "check_in_out", "Check-in is from 1 PM and check-out is by 11 AM. Early check-in or late check-out is a flat Rs 1,000.");
  const cancel = item("m-ca", "cancellation", "Cancellation is free until 1 PM the day before check-in. After that there is no refund.");
  const payment = item("m-pa", "payment", "Guests can pay online, by UPI, bank transfer or cash. On most bookings they can pay half now.");
  const limitsAll = item("m-bl", "booking_limits", "Adults can book up to the villa's maximum guests and never more than 20.");
  const limits = props.map((pr, i) => item(`m-bl-${i}`, "booking_limits", `The base number of guests is ${6 + (i % 4)} and the maximum is ${8 + (i % 6)} at ${pr.name}. Adults can book up to that maximum.`, pr));
  const pets = item("m-pe", "pets", "Small pets are welcome with prior notice.");
  const petsOnly = props.slice(0, 10).map((pr, i) => item(`m-pe-${i}`, "pets", `Pets are not allowed at ${pr.name}.`, pr));
  const rows = [
    { topic: "check_in_out", label: "Check-in & check-out", hint: "", state: "everyone", override_count: 0, items: [checkIn] },
    { topic: "cancellation", label: "Cancellation & refunds", hint: "", state: "everyone", override_count: 0, items: [cancel] },
    { topic: "payment", label: "Payment", hint: "", state: "everyone", override_count: 0, items: [payment] },
    { topic: "booking_limits", label: "Booking limits", hint: "", state: "some_differ", override_count: limits.length, items: [limitsAll, ...limits] },
    { topic: "pets", label: "Pets", hint: "", state: "some_differ", override_count: petsOnly.length, items: [pets, ...petsOnly] },
  ];
  return {
    rows, drafts: [], documents: [], unmapped_policy_ids: [],
    topics: rows.map((r) => ({ key: r.topic, label: r.label, hint: "" })),
    properties: props.map((pr, i) => ({
      id: pr.id, name: pr.name, city: pr.city, labels: [], pending_policy_ids: [],
      policy_ids: ["m-ci", "m-ca", "m-pa", `m-bl-${i}`, i < 10 ? `m-pe-${i}` : "m-pe"],
    })),
  };
}

const callDetail = {
  ...calls[0],
  transcript: "assistant: Namaste, this is Mira from HushStays. How can I help?\nuser: Hi, we are five people and want a villa near Manali from 15 to 20 November.\nassistant: Hunzuru Wabi Sabi sleeps ten and is free those dates. It is ₹30,000 a night.\nuser: Can someone call me back about the rate?",
  ai_summary: {
    booking_snapshot: { guest_name: "Aarav Mehta", intent: "Book a villa", check_in: "15 Nov", check_out: "20 Nov", nights: "5", guests: "5", property: ["Hunzuru Wabi Sabi near Manali"], budget: "Not stated", occasion: "Friends trip", language: "English", room_number: "—" },
    conversation_summary: "Group of five wants Manali 15 to 20 November and asked for a call back about the villa rate.",
    outcome: { status: "Follow-up Required", reason: "Guest asked the host to call back about the rate." },
    host_action: ["Call back about the nightly rate"], key_details: ["Villa is free on those dates"], missing_information: ["Budget"], objection_tags: ["price"],
  },
  escalations: [
    { id: "n1", channel: "escalation", message: "Guest wants a call back about the villa rate for 15 to 20 Nov.", urgency: "high", status: "new", created_at: ago(1) },
  ],
  escalation_markers: [{ tool: "escalate_to_host", guest: "Can someone call me back about the rate?", mira: null }],
};


// Bookings placed in the current month so the calendar always has content.
const ymd = (day: number) => {
  const d = new Date(now);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
};
const booking = (id: string, propertyIndex: number, from: number, to: number, over: Record<string, unknown> = {}) => ({
  id, property_id: `preview-prop-${propertyIndex}`, guest_phone: "+919811100001", guest_phone_last4: "0001", guest_name: "Aarav Mehta",
  check_in: ymd(from), check_out: ymd(to), platform: "airbnb", status: "confirmed", kind: "reservation", stay_scope: "entire_place",
  rooms_booked: null, created_at: ago(200), initial_price: 30000, negotiated_price: 27000, final_booking_price: 135000, currency: "INR",
  price_source: "host_entered", price_status: "confirmed", price_confirmed_at: ago(100), price_confirmed_by: "host",
  mira_attribution_status: "none", mira_attribution_call_session_id: null, mira_attribution_lead_id: null, mira_attribution_signals: [],
  needs_price_confirmation: false, needs_attribution_review: false, detected_price: null, ...over,
});
const bookingsFixture = [
  booking("b1", 0, 3, 7),
  booking("b2", 0, 15, 20, { platform: "manual", guest_name: "Priya Nair", final_booking_price: 118000, price_source: "mira_conversation", mira_attribution_status: "confirmed", mira_attribution_lead_id: "l1", mira_attribution_signals: ["same_property", "exact_dates", "phone_match"] }),
  booking("b3", 1, 9, 12, { guest_name: "Rohan Gupta", final_booking_price: null, price_status: "pending", needs_price_confirmation: true, detected_price: 40500 }),
  booking("b4", 1, 22, 26, { platform: "manual", kind: "blocked", guest_name: null, final_booking_price: null, price_status: "none" }),
  booking("b5", 2, 1, 5, { guest_name: "Sana Khan" }),
  booking("b6", 2, 12, 16, { stay_scope: "rooms", rooms_booked: 2, guest_name: "Meera Iyer" }),
];

// `?props=many` on the Properties page: 100 properties with a spread of bookings, to design the Calendar tab at
// scale (the grid and the finder are unreadable at that size if they are only tuned on three rows).
function manyProperties() {
  const cities = ["Goa", "Manali", "Jaipur", "Udaipur", "Coorg", "Kasol", "Hyderabad", "Mumbai"];
  return Array.from({ length: 100 }, (_, i) => ({
    ...properties[0],
    id: `big-${i}`,
    name: `${["Casa", "Villa", "Nest", "Haven", "Retreat"][i % 5]} ${String.fromCharCode(65 + (i % 26))}${Math.floor(i / 26) + 1} ${["Spacez Luxury", "Garden Stay", "Pool Villa", "Penthouse"][i % 4]}`,
    city: cities[i % cities.length],
    max_guests: 4 + (i % 9),
    photos: [], exophone: i % 3 ? `+9180400${String(i).padStart(5, "0")}` : null,
  }));
}
function manyBookings() {
  const out: ReturnType<typeof booking>[] = [];
  for (let i = 0; i < 100; i++) {
    const stays = i % 4; // 0-3 stays a month
    for (let k = 0; k < stays; k++) {
      const from = 1 + ((i * 7 + k * 9) % 24);
      out.push(booking(`bb-${i}-${k}`, i, from, from + 2 + ((i + k) % 4), { property_id: `big-${i}`, platform: (i + k) % 3 ? "airbnb" : "manual", guest_name: (i + k) % 3 ? `Guest ${i}-${k}` : null }));
    }
  }
  return out;
}


const reconciliationFixture = {
  booking: bookingsFixture[2], property_name: properties[1].name,
  conversation: { lead_id: "l1", call_session_id: "c1", guest_name: "Rohan Gupta", guest_phone: "+919811100003", lead_temperature: "warm", conversation_at: ago(30), summary: "Asked for the cottage 9 to 12 November and was quoted ₹13,500 a night." },
};
const negotiationRules = [
  { id: "n1", host_id: "preview-user", rule_type: "discount_guest_requests", condition: {}, discount_percent: 5, stages: [{ order: 0, value: 5 }, { order: 1, value: 8 }], label: null, property_ids: [], source: "ai_parsed", status: "approved", raw_source_text: null, created_at: ago(900) },
  { id: "n2", host_id: "preview-user", rule_type: "minimum_stay_nights", condition: { weekend_min_nights: 2 }, discount_percent: null, stages: null, label: null, property_ids: ["preview-prop-0"], source: "ai_parsed", status: "approved", raw_source_text: null, created_at: ago(800) },
  { id: "n3", host_id: "preview-user", rule_type: "early_checkin_fee", condition: { fee: 1500 }, discount_percent: null, stages: null, label: null, property_ids: [], source: "ai_parsed", status: "pending_validation", raw_source_text: null, created_at: ago(5) },
  { id: "n4", host_id: "preview-user", rule_type: "discount_repeat_guest", condition: {}, discount_percent: 8, stages: null, label: null, property_ids: [], source: "ai_parsed", status: "pending_validation", raw_source_text: null, created_at: ago(5) },
];
const objectionInsights = {
  by_tag: [
    { tag: "PRICE_TOO_HIGH", total_calls: 18, resolved_count: 5, unresolved_count: 13, conversion_rate: 0.28 },
    { tag: "DATES_UNAVAILABLE", total_calls: 9, resolved_count: 2, unresolved_count: 7, conversion_rate: 0.22 },
    { tag: "AMENITY_MISSING", total_calls: 3, resolved_count: 2, unresolved_count: 1, conversion_rate: 0.67 },
  ],
  baseline: { total_calls: 87, resolved_count: 31, unresolved_count: 56, conversion_rate: 0.36 },
};


const sampled = (value: number | null, n = 14) => ({ value, sample_size: n, sufficient: value !== null, min_sample_size: 5 });
const complete = { bookings_total: 14, bookings_priced: 11, bookings_missing_price: 3, is_complete: false };
const analyticsDashboard = {
  start_date: "2026-10-11", end_date: "2026-11-09", property_ids: [],
  portfolio: {
    occupancy: 0.42, revenue: 680000, adr: 14200, revpar: 5964, upcoming_revenue: 390000,
    booked_nights: 241, available_nights: 574, blocked_nights: 12, currency: "INR",
    completeness: complete, upcoming_completeness: { bookings_total: 6, bookings_priced: 6, bookings_missing_price: 0, is_complete: true },
    comparison: { start_date: "2026-09-11", end_date: "2026-10-10", change: { occupancy: 0.08, revenue: 0.12, adr: -0.03, revpar: 0.05 }, occupancy: 0.39, revenue: 607000, adr: 14640, revpar: 5680 },
  },
  funnel: { stages: [
    { key: "conversations", label: "Conversations", value: 87, unit: "conversations", rate_from_previous: null },
    { key: "enquiries", label: "Booking enquiries", value: 41, unit: "conversations", rate_from_previous: 0.47 },
    { key: "quotes", label: "Quotes given", value: 29, unit: "conversations", rate_from_previous: 0.71 },
    { key: "bookings", label: "Bookings", value: 9, unit: "guests", rate_from_previous: 0.31 },
  ] },
  impact: {
    attributed_bookings: 3, attributed_revenue: 241000, attributed_completeness: complete, awaiting_confirmation: 2,
    after_hours_opportunities: { configured: true, value: 12, share: 0.29 }, revenue_recovered: 54000,
    recovery: { busy_calls: 9, recovered: 5, converted: 1 }, resolved_by_mira: 74, resolved_by_mira_rate: 0.85, host_escalations: 5, conversations: 87,
  },
  guest_intent: { conversations_with_data: 52, categories: [
    { key: "pricing", label: "Pricing", count: 31, share: 0.6 },
    { key: "availability", label: "Availability", count: 24, share: 0.46 },
    { key: "amenities", label: "Amenities", count: 17, share: 0.33 },
    { key: "location", label: "Location and travel", count: 9, share: 0.17 },
  ] },
  pricing: {
    avg_initial_quote_per_night: sampled(15200), avg_negotiated_price_per_night: sampled(14100), avg_final_price_per_night: sampled(13900),
    negotiations: 12, negotiation_conversion: sampled(0.33, 12), avg_discount: sampled(0.07, 12), price_objections: 18, price_objection_rate: sampled(0.21, 87), currency: "INR",
  },
  needs_confirmation: { total: 3, price_missing: 3, attribution_pending: 2 },
};
const ae = (id: string, label: string, size: string, description = "What this number means.", formula = "") => ({ type: "metric", id, title: null, subtitle: null, label, description, formula: formula || null, kind: size === "sm" ? "tile" : "panel", sizes: [size], size, hidden: false, available: true, unavailable_reason: null });
const analyticsLayout = {
  entries: [
    { type: "heading", id: "h1", title: "Portfolio performance", subtitle: null, label: null, description: null, formula: null, kind: null, sizes: [], size: null, hidden: false, available: true, unavailable_reason: null },
    ae("occupancy", "Occupancy", "sm"), ae("revenue", "Revenue", "sm"), ae("adr", "ADR", "sm"), ae("revpar", "RevPAR", "sm"),
    { type: "heading", id: "h2", title: "Mira's impact", subtitle: null, label: null, description: null, formula: null, kind: null, sizes: [], size: null, hidden: false, available: true, unavailable_reason: null },
    ae("attributed_bookings", "Mira bookings", "sm"), ae("attributed_revenue", "Mira revenue", "sm"), ae("resolved_by_mira", "Resolved by Mira", "sm"), ae("host_escalations", "Escalations", "sm"),
    ae("booking_funnel", "Booking funnel", "half"), ae("guest_intent", "What guests ask about", "half"),
    ae("negotiation_conversion", "Negotiation conversion", "sm"), ae("avg_discount", "Average discount", "sm"), ae("price_objections", "Price objections", "sm"), ae("final_price", "Final price", "sm"),
  ],
  revision: 3, is_default: true, updated_at: null,
};
const agentConfig = {
  config: {
    collect: { dates: "required", guests: "required", purpose: "optional", location: "optional", budget: "off", email: "off" },
    hot_lead: { hot_on: ["availability_confirmed", "pricing_requested"] },
    booking: { confirm_by: "host", active_when: "confirmed" },
    payment: { kind: "split", split_percent: 30, balance_due_days_before_checkin: 7, hold_minutes: 30 },
    busy_calls: { mode: "callback_invite", callback_wait_minutes: 10 },
  },
  payment_overrides: { "preview-prop-1": { kind: "full" } },
};
const guestRows = [
  { id: "g1", phone: "+919811100001", name: "Aarav Mehta", total_stays: 3, call_count: 3, facts: {}, preferences: { room: "High floor" }, notes: "Prefers WhatsApp.", last_property_id: "preview-prop-0", preferred_language: "english", last_outcome: "Asked for a call back", last_follow_up: "Call about the villa rate", last_call_at: ago(2), conversation_summaries: [], created_at: ago(900) },
  { id: "g2", phone: "+919811100002", name: "Priya Nair", total_stays: 1, call_count: 1, facts: {}, preferences: {}, notes: null, last_property_id: null, preferred_language: "hindi", last_outcome: null, last_follow_up: null, last_call_at: ago(30), conversation_summaries: [], created_at: ago(500) },
  { id: "g3", phone: "+919811100003", name: null, total_stays: 0, call_count: 0, facts: {}, preferences: {}, notes: null, last_property_id: null, preferred_language: null, last_outcome: null, last_follow_up: null, last_call_at: null, conversation_summaries: [], created_at: ago(100) },
];
const guestDetail = {
  ...guestRows[0], lifetime_revenue: 412000,
  conversation_summaries: [
    { call_session_id: "c1", property_id: "preview-prop-0", property_name: "Hunzuru Wabi Sabi Villa near Manali", date: ago(48), summary: "Group of five wants Manali 15 to 20 November and asked for a call back about the villa rate.", lead_temperature: "hot" },
    { call_session_id: "c2", property_id: "preview-prop-1", property_name: "The Slow-life Cottage & Bonnfire near Kasol", date: ago(900), summary: "Stayed two nights in March, asked about the bonfire.", lead_temperature: "warm" },
  ],
  recent_calls: [{ id: "c1", property_id: "preview-prop-0", property_name: "Hunzuru Wabi Sabi Villa near Manali", status: "completed", ai_summary: callDetail.ai_summary, started_at: ago(2) }],
};

const previewTicket = {
    id: "preview-ticket-1", number: 1042, kind: "stay_request", summary: "Late check-out? Asha Rao at Woodhouse Farm", urgency: "high", status: "open", source: "tool",
    detail: "Asha Rao has a confirmed booking at Woodhouse Farm (18 Dec 2026 to 20 Dec 2026) and asks for late check-out (around 3 pm). The flat charge is ₹1,000. Can the villa do it? Approve to send the guest a payment link on WhatsApp, or decline and the guest is told the team cannot.",
    created_at: ago(20), resolved_at: null, property_id: "preview-prop-2", property_name: "Woodhouse Farm", call_session_id: "c1", guest_name: "Asha Rao", guest_phone: "+919876543210",
    notification_id: null, booking_lead_id: "a1", booking_phase: "in_stay",
  };
// The Tickets page: open ones the way the host sees them (some past the 24 h SLA), one done and one dismissed.
const hoursAgo = (h: number) => new Date(Date.now() - h * 3600000).toISOString();
const tk = (n: number, kind: string, summary: string, detail: string, h: number, guest: string | null, phone: string, property: string | null, over: Record<string, unknown> = {}) => ({
  id: `preview-tk-${n}`, number: n, kind, summary, detail, urgency: "medium", status: "open", source: "post_call", created_at: hoursAgo(h), resolved_at: null,
  property_id: property ? "preview-prop-2" : null, property_name: property, call_session_id: "c1", guest_name: guest, guest_phone: phone,
  notification_id: null, booking_lead_id: null, booking_phase: null, ...over,
});
const openTickets = [
  tk(1033, "photos", "Send photos of Mosaic Manor 5 BHK Elegant Spacez Luxury Villa", "Mira told the guest:\n- Host will send the list and photos of the villas to the guest's WhatsApp", 222, null, "9326359081", "Mosaic Manor 5 BHK Elegant Spacez Luxury Villa"),
  tk(1035, "photos", "Send photos of 4BHK Jugglers Rest Spacez Villa in Indiranagar", "Mira told the guest:\n- Host will send the property photos via WhatsApp", 215, "अभ्यास", "8130026321", "4BHK Jugglers Rest Spacez Villa in Indiranagar"),
  tk(1036, "escalation", "Unable to send payment link due to system error", "Escalation for your account.\n\nAlso promised on the call:\n- Host will send the payment link via WhatsApp shortly", 214, "अभ्यास", "8130026321", null),
  tk(1039, "promise", "Check availability of Bombay Breeze Cosy Spacez Luxury for 2–4 December", "Mira told the guest:\n- Check availability for 2 December to 4 December", 199, null, "08758120580", "Bombay Breeze Cosy Spacez Luxury"),
  tk(1041, "escalation", "Payment link issue for Garden Bliss Spacez Private Villa", "Escalation for your account.\n\nAlso promised on the call:\n- Host will send payment link via WhatsApp to the provided number\n- Host will follow up on WhatsApp to confirm the booking", 165, "Dhruv Chaudhary", "8527368100", "Garden Bliss Spacez Private Villa", { booking_lead_id: "a2", booking_phase: "upcoming" }),
  tk(1048, "promise", "Check availability for the requested night", "Mira told the guest:\n- Check availability for the requested night", 0.9, null, "08130026321", null),
];
const resolvedTickets = [
  tk(1030, "whatsapp", "Send the brochure on WhatsApp", "Mira told the guest:\n- Host will send the brochure", 80, "Rohan Gupta", "9811100003", "Woodhouse Farm", { status: "done", resolved_at: hoursAgo(30) }),
  tk(1029, "escalation", "Call back about the group booking", "Escalation for your account.", 120, "Priya Nair", "9811100002", null, { status: "dismissed", resolved_at: hoursAgo(100) }),
];
// Leads -> Active bookings: one guest in stay with two unseen requests, and upcoming guests in each payment state.
const dayFromNow = (n: number) => new Date(Date.now() + n * 86400000).toISOString().slice(0, 10);
const at = (n: number, time: string) => `${dayFromNow(n)}T${time}:00+05:30`;
const pay = (state: string, label: string, tone: string, extra: Record<string, unknown> = {}) => ({
  state, label, tone, payment_down: false, amount_due: 14700, total_amount: 14700, balance: null, balance_due_on: null, paid_at: null,
  link_sent_at: null, hold_expires_at: null, short_url: null, stay_code: null, request_id: "preview-pay", ...extra,
});
const guest = (id: string, name: string, villa: string, inDays: number, nights: number, phase: string, payment: unknown, activities: unknown[] = []) => ({
  lead_id: id, guest_name: name, phone: "+919876543210", property_id: "preview-prop-2", property_name: villa,
  check_in: dayFromNow(inDays), check_out: dayFromNow(inDays + nights), check_in_at: at(inDays, "14:00"), check_out_at: at(inDays + nights, "11:00"),
  nights, num_guests: 8, phase, early_checkin: false, late_checkout: false, payment, activity_count: activities.length, activities,
  ticket_count: 0, tickets: [],
});
const activeBookings = {
  active_when: "link_sent",
  payment_down: false,
  unread_activity: 2,
  booked_open_tickets: 0,
  in_stay: [
    guest("a1", "Asha Rao", "Deccan Escape", -1, 3, "in_stay", pay("part_paid", "Part paid", "pending", { amount_due: 7350, balance: 7350, balance_due_on: dayFromNow(1), stay_code: "DECC-0007" }), [
      { id: "n1", message: "Needs extra towels and a hair dryer", urgency: "medium", created_at: new Date(Date.now() - 20 * 60000).toISOString() },
      { id: "n2", message: "Asked for a late check-out around 3 pm", urgency: "high", created_at: new Date(Date.now() - 5 * 60000).toISOString() },
    ]),
  ].map((g) => (g.lead_id === "a1" ? { ...g, ticket_count: 1, tickets: [previewTicket], late_checkout: true } : g)),
  upcoming: [
    guest("a2", "Ravi Kumar", "Woodhouse Farm", 3, 2, "upcoming", pay("paid", "Paid", "live", { stay_code: "WOOD-0003" })),
    guest("a3", "Meena Shah", "Casa Blu", 6, 2, "upcoming", pay("link_sent", "Link sent, awaiting payment", "progress", { hold_expires_at: at(0, "23:30"), short_url: "https://rzp.io/l/abc" })),
    guest("a4", "Rohan Das", "Deccan Escape", 9, 4, "upcoming", pay("payment_failed", "Payment failed, link open", "orange", { hold_expires_at: at(0, "23:30"), short_url: "https://rzp.io/l/def" })),
    guest("a5", "Isha Verma", "Casa Blu", 14, 2, "upcoming", pay("delivery_failed", "Link not delivered", "destructive", { short_url: "https://rzp.io/l/ghi" })),
    guest("a6", "Karan Mehta", "Woodhouse Farm", 20, 3, "upcoming", pay("no_link", "No payment link", "neutral", { amount_due: null, total_amount: null })),
  ],
};

const routes: Array<[RegExp, unknown]> = [
  [/^\/analytics\/overview/, overview],
  [/^\/leads/, leads],
  [/^\/calls\/[^/]+/, callDetail],
  [/^\/calls/, calls],
  [/^\/faq\/gaps|^\/faq-gaps|^\/unanswered/, faqGaps],
  // Spacez only: an early check-in / late check-out request waiting for the team's yes / no.
  [/^\/tickets\/summary/, { open: 6, booked_open: 1 }],
  [/^\/tickets/, openTickets],
  [/^\/bookings\/active\/activity-count/, { count: 2 }],
  [/^\/bookings\/active/, activeBookings],
  [/^\/bookings\/reconciliation/, { items: [], total: 0 }],
  [/^\/preferences\/navigation/, navigation],
  [/^\/auth\/me\/call-hours-status/, { enabled: false, current_owner: "MIRA", checked_at: "2026-11-09T10:00:00Z" }],
  [/^\/auth\/me/, me],
  [/^\/capabilities/, capabilities],
  [/^\/onboarding/, onboarding],
  [/^\/preferences\/overview-widgets/, overviewWidgets],
  [/^\/notification-settings/, notificationSettings],
  [/^\/policies/, policies],
  [
    /^\/agent-config$/,
    {
      config: {
        collect: {
          dates: "optional", guests: "required", purpose: "optional", location: "optional", budget: "optional", email: "off",
          custom: [{ id: "arrival_time", label: "Arrival time", kind: "time", mode: "required" }, { id: "any_pets", label: "Any pets?", kind: "yes_no", mode: "optional" }],
        },
        hot_lead: { hot_on: ["availability_confirmed", "pricing_requested", "negotiation_initiated"], rules: [{ field: "guests", op: "gte", value: 10 }] },
        booking: { confirm_by: "host" },
        payment: { kind: "full", split_percent: 30, balance_due_days_before_checkin: 7, hold_minutes: 60 },
        busy_calls: { mode: "callback_invite", callback_wait_minutes: 5 },
      },
      payment_overrides: {},
    },
  ],
  [/^\/faq$/, faqEntries],
  [/^\/bookings\/[^/]+\/reconciliation/, reconciliationFixture],
  [/^\/bookings$/, bookingsFixture],
  [/^\/guests\/[^/]+/, guestDetail],
  [/^\/guests/, guestRows],
  [/^\/analytics\/dashboard/, analyticsDashboard],
  [/^\/preferences\/analytics-widgets/, analyticsLayout],
  [/^\/agent-config/, agentConfig],
  [/^\/negotiation-rules/, negotiationRules],
  [/^\/analytics\/objection-insights/, objectionInsights],
  [/^\/properties/, properties],
  [/^\/technicians/, technicians],
  [/^\/billing/, billing],
  [/^\/payments/, []],
  [/^\/notifications/, []],
];

export async function previewResponse<T>(path: string, options: RequestInit): Promise<T> {
  const method = (options.method ?? "GET").toUpperCase();
  const clean = path.split("?")[0];
  if (method === "POST" && /^\/pricing\/quote/.test(clean))
    return { nights: 4, base_total: 120000, discount_percent: 5, discount_amount: 6000, total: 114000, per_night_avg: 28500 } as T;
  if (method !== "GET") return {} as T; // saves are accepted and ignored in preview
  if (typeof window !== "undefined" && new URLSearchParams(window.location.search).get("props") === "many") {
    if (/^\/properties$/.test(clean)) return manyProperties() as T;
    if (/^\/bookings$/.test(clean)) return manyBookings() as T;
  }
  if (typeof window !== "undefined" && /^\/policies$/.test(clean) && new URLSearchParams(window.location.search).get("policies") === "many") {
    return manyPolicies() as T;
  }
  // `?me=503` (or 409 / 403 / 401) makes the profile fetch fail, to design the account-problem screen.
  if (typeof window !== "undefined" && /^\/auth\/me$/.test(clean)) {
    const failWith = Number(new URLSearchParams(window.location.search).get("me"));
    if (failWith >= 400) {
      const messages: Record<number, string> = {
        403: "This account has been deactivated. Contact support to get it restored.",
        409: "This email is already linked to a different sign-in. Sign in the way you did before, or contact support.",
      };
      throw new ApiError(failWith, messages[failWith] ?? "preview failure");
    }
  }
  // On the onboarding route, show a brand-new host so the wizard renders.
  if (typeof window !== "undefined" && window.location.pathname.startsWith("/dashboard/onboarding")) {
    if (/^\/onboarding/.test(clean)) return { ...onboarding, status: "in_progress", current_step: "profile", completed_at: null } as T;
    if (/^\/auth\/me$/.test(clean)) return { ...me, name: "", lead_exophone: null, business_name: null } as T;
  }
  // The Tickets page asks for the open and the closed ones separately (the route table matches the path only).
  if (clean === "/tickets" && /state=resolved/.test(path)) return resolvedTickets as T;
  const hit = routes.find(([re]) => re.test(clean));
  if (!hit) throw new ApiError(404, "Not available in design preview");
  return hit[1] as T;
}
