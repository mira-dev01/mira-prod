"use client";

import { useState } from "react";
import { toast } from "sonner";
import { ChevronRight, Plus, Search } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Cell, CellTitle, FieldRow, Sheet, WideCell } from "@/components/ui/sheet";
import { DictationTextarea } from "@/components/ui/dictation-textarea";
import { ExpandableText } from "@/components/expandable-text";
import { Input } from "@/components/ui/input";
import { RightPanel, RightPanelFooterButton } from "@/components/ui/right-panel";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusChip } from "@/components/status-chip";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { useAsync } from "@/hooks/use-async";
import { api, ApiError } from "@/lib/api";
import { cn, matchesSearch } from "@/lib/utils";
import { UnansweredQuestionsCard } from "@/components/unanswered-questions-card";
import {
  ALL_PROPERTIES,
  PropertyScopePicker,
  scopeFromPropertyIds,
  scopeLabel,
  scopePayload,
  type PropertyScope,
} from "@/components/property-scope-picker";
import type { FaqEntryOut } from "@/lib/types";

type FaqGroup = { entry: FaqEntryOut; rows: FaqEntryOut[] };

/** Collapses the rows of one FAQ applied to several properties into one item. */
function groupEntries(entries: FaqEntryOut[]): FaqGroup[] {
  const byGroup = new Map<string, FaqGroup>();
  const out: FaqGroup[] = [];
  for (const entry of entries) {
    if (!entry.group_id) {
      out.push({ entry, rows: [entry] });
      continue;
    }
    const existing = byGroup.get(entry.group_id);
    if (existing) {
      existing.rows.push(entry);
    } else {
      const group = { entry, rows: [entry] };
      byGroup.set(entry.group_id, group);
      out.push(group);
    }
  }
  return out;
}

/** FAQs with no category are listed together under this key. */
const UNCATEGORIZED = "__none";
const ALL = "all";
const NEW_CATEGORY = "__new";
const NO_CATEGORY = "__nocat";
/** Offered in the category dropdown even before any FAQ uses them. */
const DEFAULT_CATEGORIES = ["check-in", "check-out", "wifi", "parking", "food", "amenities", "house rules", "pets", "payments", "nearby", "safety"];

/** The "type" a FAQ is listed under: its category, compared without case or stray spaces. */
function typeKey(faq: FaqGroup): string {
  return (faq.entry.category ?? "").trim().toLowerCase() || UNCATEGORIZED;
}

function typeLabel(key: string, faq: FaqGroup): string {
  if (key === UNCATEGORIZED) return "Uncategorized";
  const text = (faq.entry.category ?? "").trim();
  return text.charAt(0).toUpperCase() + text.slice(1);
}

type TypeGroup = { key: string; label: string; faqs: FaqGroup[] };

/** Groups FAQs by type, A to Z, with the uncategorized ones last. */
function groupByType(faqs: FaqGroup[]): TypeGroup[] {
  const byKey = new Map<string, TypeGroup>();
  for (const faq of faqs) {
    const key = typeKey(faq);
    const group = byKey.get(key) ?? { key, label: typeLabel(key, faq), faqs: [] };
    group.faqs.push(faq);
    byKey.set(key, group);
  }
  return [...byKey.values()].sort((a, b) => {
    if (a.key === UNCATEGORIZED) return 1;
    if (b.key === UNCATEGORIZED) return -1;
    return a.label.localeCompare(b.label);
  });
}

function sameScope(a: PropertyScope, b: PropertyScope): boolean {
  if (a.all || b.all) return a.all === b.all;
  return a.ids.length === b.ids.length && a.ids.every((id) => b.ids.includes(id));
}

function scopeText(faq: FaqGroup, properties: { id: string; name: string }[] | null | undefined): string {
  const scope = scopeFromPropertyIds(faq.rows.map((row) => row.property_id));
  if (scope.all || scope.ids.length === 1) return scopeLabel(scope, properties);
  return scope.ids.map((id) => properties?.find((p) => p.id === id)?.name ?? "Property").join(", ");
}

export default function FaqPage() {
  const { data: properties } = useAsync(() => api.properties.list(), []);
  const { data: entries, loading, refetch } = useAsync(() => api.faq.list(), []);

  const [addOpen, setAddOpen] = useState(false);
  // The same panel adds a new entry or edits an existing one.
  const [editingId, setEditingId] = useState<string | null>(null);
  const [scope, setScope] = useState<PropertyScope>(ALL_PROPERTIES);
  // The scope the entry had when the panel opened, to know if it changed.
  const [originalScope, setOriginalScope] = useState<PropertyScope>(ALL_PROPERTIES);
  const [question, setQuestion] = useState("");
  const [answer, setAnswer] = useState("");
  const [category, setCategory] = useState("");
  // True while the host is typing a category that is not in the list yet.
  const [addingCategory, setAddingCategory] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [search, setSearch] = useState("");
  const [propertyFilter, setPropertyFilter] = useState(ALL);
  const [typeFilter, setTypeFilter] = useState(ALL);
  // A type the host opened or closed by hand; otherwise a type is open only while a filter or search is on.
  const [typeOpen, setTypeOpen] = useState<Record<string, boolean>>({});

  // One logical FAQ can be stored as several rows (one per property, sharing
  // a group_id). The table shows it once, with the full list of properties.
  const faqs = groupEntries(entries ?? []);
  const scopeOf = (faq: FaqGroup) => scopeFromPropertyIds(faq.rows.map((row) => row.property_id));

  // A FAQ for every property (property_id null) applies to whichever property is picked.
  const appliesToProperty = (faq: FaqGroup, propertyId: string) =>
    faq.rows.some((row) => row.property_id === null || row.property_id === propertyId);

  const filteredEntries = faqs.filter(
    (faq) =>
      (propertyFilter === ALL || appliesToProperty(faq, propertyFilter)) &&
      (typeFilter === ALL || typeKey(faq) === typeFilter) &&
      matchesSearch(search, [
        faq.entry.question,
        faq.entry.answer,
        scopeLabel(scopeOf(faq), properties),
        faq.entry.category,
        faq.entry.status,
      ])
  );
  // The type picker lists every type the host has, with its count, whatever else is filtered.
  const typeOptions = groupByType(faqs);
  const typeGroups = groupByType(filteredEntries);
  // Existing categories first-class, plus the defaults; compared without case.
  const categoryOptions = (() => {
    const seen = new Map<string, string>();
    for (const name of [...DEFAULT_CATEGORIES, ...faqs.map((f) => (f.entry.category ?? "").trim())]) {
      if (name && !seen.has(name.toLowerCase())) seen.set(name.toLowerCase(), name);
    }
    const current = category.trim();
    if (current && !seen.has(current.toLowerCase())) seen.set(current.toLowerCase(), current);
    return [...seen.values()].sort((a, b) => a.localeCompare(b));
  })();
  const filtersActive = search.trim() !== "" || propertyFilter !== ALL || typeFilter !== ALL;

  function clearFilters() {
    setSearch("");
    setPropertyFilter(ALL);
    setTypeFilter(ALL);
  }

  function resetForm() {
    setQuestion("");
    setAnswer("");
    setCategory("");
    setAddingCategory(false);
    setScope(ALL_PROPERTIES);
    setOriginalScope(ALL_PROPERTIES);
    setEditingId(null);
  }

  function openAdd() {
    resetForm();
    setAddOpen(true);
  }

  function openEdit(faq: FaqGroup) {
    const { entry } = faq;
    const current = scopeOf(faq);
    setEditingId(entry.id);
    setQuestion(entry.question);
    setAnswer(entry.answer);
    setCategory(entry.category ?? "");
    setAddingCategory(false);
    setScope(current);
    setOriginalScope(current);
    setAddOpen(true);
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setSubmitting(true);
    const fields = { question, answer, category: category.trim() || null };
    try {
      if (editingId) {
        // Editing keeps the entry's status (verified stays verified). Content
        // edits apply to every property the FAQ covers; the scope is its own call.
        await api.faq.update(editingId, fields);
        if (!sameScope(scope, originalScope)) await api.faq.setScope(editingId, scopePayload(scope));
        toast.success("FAQ entry updated");
      } else {
        await api.faq.create({
          ...fields,
          ...(scope.all ? { property_id: null } : { property_ids: scope.ids }),
          status: "verified",
          verified_by: "host",
        });
        toast.success("FAQ entry added");
      }
      resetForm();
      setAddOpen(false);
      refetch();
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : editingId ? "Failed to update FAQ entry" : "Failed to add FAQ entry");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleToggleVerified(id: string, currentStatus: string) {
    try {
      await api.faq.update(id, { status: currentStatus === "verified" ? "pending" : "verified", verified_by: "host" });
      refetch();
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "Failed to update FAQ entry");
    }
  }

  async function handleDelete(id: string) {
    try {
      // Removing from this page removes the whole FAQ, from every property.
      await api.faq.remove(id, { group: true });
      toast.success("FAQ entry removed");
      refetch();
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "Failed to remove FAQ entry");
    }
  }

  return (
    <div className="min-w-0 space-y-6">
      <div className="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <h1 className="page-title">FAQ knowledge base</h1>
        <Button variant="cta" className="self-start" onClick={openAdd}>
          <Plus className="size-4" />
          Add new
        </Button>
      </div>

      <Sheet>
        <UnansweredQuestionsCard inSheet collapsible className="md:col-span-12" />

        <Cell className="min-w-0 gap-0 p-0">
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-5 py-4">
            <CellTitle>FAQ entries by type</CellTitle>
            {entries && entries.length > 0 && (
              <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto">
                <div className="w-full sm:w-56">
                  <Input
                    placeholder="Search FAQ…"
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                    leadingIcon={<Search />}
                  />
                </div>
                <Select value={propertyFilter} onValueChange={(v) => v && setPropertyFilter(v)}>
                  <SelectTrigger className="w-full sm:w-48" aria-label="Filter by property">
                    <SelectValue>
                      {(value: string) =>
                        value === ALL ? "All properties" : (properties?.find((p) => p.id === value)?.name ?? "All properties")
                      }
                    </SelectValue>
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={ALL}>All properties</SelectItem>
                    {properties?.map((p) => (
                      <SelectItem key={p.id} value={p.id}>
                        {p.name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <Select value={typeFilter} onValueChange={(v) => v && setTypeFilter(v)}>
                  <SelectTrigger className="w-full sm:w-44" aria-label="Filter by type">
                    <SelectValue>
                      {(value: string) =>
                        value === ALL ? "All types" : (typeOptions.find((t) => t.key === value)?.label ?? "All types")
                      }
                    </SelectValue>
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={ALL}>All types</SelectItem>
                    {typeOptions.map((t) => (
                      <SelectItem key={t.key} value={t.key}>
                        {t.label} ({t.faqs.length})
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            )}
          </div>
          {loading ? (
            <Skeleton className="m-5 h-64" />
          ) : !entries || entries.length === 0 ? (
            <p className="p-5 text-sm text-muted-foreground">No FAQ entries yet.</p>
          ) : filteredEntries.length === 0 ? (
            <div className="flex flex-wrap items-center gap-3 p-5">
              <p className="text-sm text-muted-foreground">No FAQ entries match these filters.</p>
              <Button variant="outline" size="sm" onClick={clearFilters}>
                Clear filters
              </Button>
            </div>
          ) : (
            <div className="divide-y divide-border">
              {typeGroups.map((group) => {
                const isOpen = typeOpen[group.key] ?? filtersActive;
                const unverified = group.faqs.filter((faq) => faq.entry.status !== "verified").length;
                return (
                  <section key={group.key}>
                    <button
                      type="button"
                      aria-expanded={isOpen}
                      onClick={() => setTypeOpen((open) => ({ ...open, [group.key]: !isOpen }))}
                      className="flex w-full items-center gap-3 px-5 py-3.5 text-left transition-colors hover:bg-muted/40 focus-visible:bg-muted/40 focus-visible:outline-none"
                    >
                      <ChevronRight className={cn("size-4 shrink-0 text-muted-foreground transition-transform", isOpen && "rotate-90")} />
                      <span className="min-w-0 flex-1 truncate text-sm font-medium">{group.label}</span>
                      {unverified > 0 && <span className="shrink-0 text-xs text-muted-foreground">{unverified} unverified</span>}
                      <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
                        {group.faqs.length} {group.faqs.length === 1 ? "entry" : "entries"}
                      </span>
                    </button>
                    {isOpen && (
                      <div className="min-w-0 overflow-auto px-3 pb-3">
                        <Table>
                          <TableHeader>
                            <TableRow>
                              <TableHead>Question</TableHead>
                              <TableHead>Answer</TableHead>
                              <TableHead>Applies to</TableHead>
                              <TableHead>Status</TableHead>
                              <TableHead className="w-48" />
                            </TableRow>
                          </TableHeader>
                          <TableBody>
                            {group.faqs.map((faq) => {
                              const entry = faq.entry;
                              return (
                                <TableRow key={entry.id} className="align-top">
                                  <TableCell className="w-[200px] max-w-[200px] py-3">
                                    <ExpandableText text={entry.question} maxLength={60} />
                                  </TableCell>
                                  <TableCell className="w-[240px] max-w-[240px] py-3 text-muted-foreground">
                                    <ExpandableText text={entry.answer} maxLength={90} />
                                  </TableCell>
                                  <TableCell className="py-3 break-words whitespace-normal">{scopeText(faq, properties)}</TableCell>
                                  <TableCell className="py-3">
                                    <StatusChip status={entry.status} tone={entry.status === "verified" ? "live" : "pending"} />
                                  </TableCell>
                                  <TableCell className="py-3">
                                    <div className="flex flex-wrap gap-2">
                                      <Button variant="outline" size="sm" onClick={() => openEdit(faq)}>
                                        Edit
                                      </Button>
                                      <Button variant="outline" size="sm" onClick={() => handleToggleVerified(entry.id, entry.status)}>
                                        {entry.status === "verified" ? "Unverify" : "Verify"}
                                      </Button>
                                      <Button variant="ghost" size="sm" onClick={() => handleDelete(entry.id)}>
                                        Remove
                                      </Button>
                                    </div>
                                  </TableCell>
                                </TableRow>
                              );
                            })}
                          </TableBody>
                        </Table>
                      </div>
                    )}
                  </section>
                );
              })}
            </div>
          )}
        </Cell>
      </Sheet>

      <RightPanel
        open={addOpen}
        onOpenChange={(open) => {
          setAddOpen(open);
          if (!open) resetForm();
        }}
        title={editingId ? "Edit FAQ entry" : "Add FAQ entry"}
        footer={
          <RightPanelFooterButton type="submit" form="add-faq-form" disabled={submitting}>
            {submitting ? "Saving…" : editingId ? "Save changes" : "Add (verified)"}
          </RightPanelFooterButton>
        }
      >
        <form id="add-faq-form" onSubmit={handleSubmit}>
          <Sheet>
            <WideCell>
              <FieldRow label="Applies to" htmlFor="faq-scope">
                <PropertyScopePicker id="faq-scope" value={scope} onChange={setScope} properties={properties} />
              </FieldRow>
              <FieldRow label="Category" htmlFor="category">
                <div className="space-y-2">
                  <Select
                    value={addingCategory ? NEW_CATEGORY : category.trim() ? category.trim() : NO_CATEGORY}
                    onValueChange={(v) => {
                      if (!v) return;
                      if (v === NEW_CATEGORY) {
                        setAddingCategory(true);
                        setCategory("");
                      } else {
                        setAddingCategory(false);
                        setCategory(v === NO_CATEGORY ? "" : v);
                      }
                    }}
                  >
                    <SelectTrigger id="category" className="w-full">
                      <SelectValue>
                        {(value: string) =>
                          value === NEW_CATEGORY ? "New category…" : value === NO_CATEGORY ? "No category" : value.charAt(0).toUpperCase() + value.slice(1)
                        }
                      </SelectValue>
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value={NO_CATEGORY}>No category</SelectItem>
                      {categoryOptions.map((name) => (
                        <SelectItem key={name} value={name}>
                          {name.charAt(0).toUpperCase() + name.slice(1)}
                        </SelectItem>
                      ))}
                      <SelectItem value={NEW_CATEGORY}>+ New category…</SelectItem>
                    </SelectContent>
                  </Select>
                  {addingCategory && (
                    <Input
                      autoFocus
                      aria-label="New category name"
                      placeholder="e.g. laundry"
                      maxLength={64}
                      value={category}
                      onChange={(e) => setCategory(e.target.value)}
                    />
                  )}
                </div>
              </FieldRow>
              <FieldRow label="Question" htmlFor="question" required>
                <Input id="question" required value={question} onChange={(e) => setQuestion(e.target.value)} />
              </FieldRow>
              <FieldRow label="Answer" htmlFor="answer" required>
                <DictationTextarea id="answer" required value={answer} onValueChange={setAnswer} />
              </FieldRow>
            </WideCell>
          </Sheet>
        </form>
      </RightPanel>
    </div>
  );
}
