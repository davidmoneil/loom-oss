import { useEffect, useState, useCallback } from "react";
import {
  BarChart, Bar, LineChart, Line, AreaChart, Area, PieChart, Pie, Cell,
  XAxis, YAxis, CartesianGrid, Tooltip, Legend,
} from "recharts";
import Chart, { CHART_COLORS, axisProps, tooltipStyle } from "../components/Chart.jsx";
import StatCard from "../components/StatCard.jsx";
import { Header } from "./Overview.jsx";
import { api, fmtBucketLabel, fmtCompact } from "../api.js";

const WIDGETS = [
  { id: "line", label: "Line", hint: "Trend over time" },
  { id: "area", label: "Area", hint: "Stacked trend" },
  { id: "bar", label: "Bar", hint: "Compare groups" },
  { id: "pie", label: "Pie", hint: "Share of total" },
  { id: "stat", label: "Stat", hint: "One number" },
];
const HOURS = [
  { label: "24h", v: 24, bucket: 3600 },
  { label: "7d", v: 168, bucket: 6 * 3600 },
  { label: "30d", v: 720, bucket: 86400 },
];
const needsTime = (w) => w === "line" || w === "area";

const sel = "rounded border border-border bg-card px-2 py-1.5 text-sm text-gray-200";
const label = "mb-1 block text-xs uppercase tracking-wide text-gray-500";

export default function MetricBuilder() {
  const [fields, setFields] = useState(null);
  const [widget, setWidget] = useState(null);
  const [measure, setMeasure] = useState("requests");
  const [agg, setAgg] = useState("count");
  const [groupBy, setGroupBy] = useState("");
  const [filters, setFilters] = useState([]);
  const [range, setRange] = useState(HOURS[1]);
  const [result, setResult] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [updatedAt, setUpdatedAt] = useState(null);

  useEffect(() => {
    api.metricFields().then(setFields).catch((e) => setError(e.message));
  }, []);

  const m = fields?.measures.find((x) => x.name === measure);
  const aggs = m?.aggregations || ["count"];
  useEffect(() => {
    if (!aggs.includes(agg)) setAgg(aggs[0]);
  }, [measure]); // eslint-disable-line react-hooks/exhaustive-deps

  const effGroup = widget === "stat" ? "" : groupBy || (widget === "pie" || widget === "bar" ? "model" : "");

  const run = useCallback(async () => {
    if (!widget) return;
    setLoading(true);
    try {
      const res = await api.metricQuery({
        measure,
        aggregation: aggs.includes(agg) ? agg : aggs[0],
        group_by: effGroup || null,
        filters: filters.filter((f) => f.field && f.value !== ""),
        hours: range.v,
        bucket_seconds: needsTime(widget) ? range.bucket : null,
      });
      setResult(res);
      setUpdatedAt(new Date());
      setError(null);
    } catch (e) {
      setError(e.message);
    } finally {
      setLoading(false);
    }
  }, [widget, measure, agg, effGroup, filters, range]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    run();
  }, [run]);

  const series = result?.series || [];
  const keys = series.map((s) => s.key);
  const timeData = (() => {
    const by = new Map();
    series.forEach((s) =>
      s.points.forEach((p) => {
        const row = by.get(p.ts) || { ts: p.ts, label: fmtBucketLabel(p.ts, range.bucket) };
        row[s.key] = p.value;
        by.set(p.ts, row);
      })
    );
    return [...by.values()].sort((a, b) => a.ts - b.ts);
  })();
  const totals = series.map((s) => ({ name: s.key, value: s.total }));
  const grand = series.reduce((a, s) => a + s.total, 0);
  const title = `${agg === "count" ? "" : agg + " of "}${measure}${effGroup ? " by " + effGroup : ""}`;
  const empty = !loading && series.length === 0;

  const setFilter = (i, patch) =>
    setFilters(filters.map((f, j) => (j === i ? { ...f, ...patch } : f)));

  return (
    <div className="p-6">
      <Header title="Metric Builder" updatedAt={updatedAt} error={error} onRefresh={widget ? run : null} />

      <h2 className="mt-4 text-sm font-semibold text-gray-300">1. Pick a widget</h2>
      <div className="mt-2 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
        {WIDGETS.map((w) => (
          <button
            key={w.id}
            onClick={() => setWidget(w.id)}
            className={`rounded-lg border p-3 text-left ${
              widget === w.id ? "border-blue-500 bg-blue-500/10" : "border-border bg-card hover:border-gray-500"
            }`}
          >
            <div className="font-medium text-white">{w.label}</div>
            <div className="text-xs text-gray-500">{w.hint}</div>
          </button>
        ))}
      </div>

      {widget && fields && (
        <div className="mt-6 grid gap-6 lg:grid-cols-[320px_1fr]">
          <div className="space-y-4 rounded-lg border border-border bg-card p-4">
            <h2 className="text-sm font-semibold text-gray-300">2. Pick fields</h2>
            <div>
              <label className={label}>Measure</label>
              <select className={`${sel} w-full`} value={measure} onChange={(e) => setMeasure(e.target.value)}>
                {fields.measures.map((x) => (
                  <option key={x.name} value={x.name}>{x.name}</option>
                ))}
              </select>
            </div>
            {aggs.length > 1 && (
              <div>
                <label className={label}>Aggregation</label>
                <select className={`${sel} w-full`} value={agg} onChange={(e) => setAgg(e.target.value)}>
                  {aggs.map((a) => <option key={a}>{a}</option>)}
                </select>
              </div>
            )}
            {widget !== "stat" && (
              <div>
                <label className={label}>Split by</label>
                <select className={`${sel} w-full`} value={groupBy} onChange={(e) => setGroupBy(e.target.value)}>
                  <option value="">{widget === "pie" || widget === "bar" ? "model (default)" : "none"}</option>
                  {fields.dimensions.map((d) => (
                    <option key={d.name} value={d.name}>{d.name}</option>
                  ))}
                </select>
              </div>
            )}
            <div>
              <label className={label}>Time range</label>
              <div className="flex gap-2">
                {HOURS.map((h) => (
                  <button
                    key={h.label}
                    onClick={() => setRange(h)}
                    className={`rounded px-3 py-1 text-sm ${
                      range.label === h.label ? "bg-blue-600 text-white" : "bg-gray-800 text-gray-300"
                    }`}
                  >
                    {h.label}
                  </button>
                ))}
              </div>
            </div>
            <div>
              <label className={label}>Filters</label>
              {filters.map((f, i) => (
                <div key={i} className="mb-2 flex gap-2">
                  <select className={`${sel} w-1/2`} value={f.field} onChange={(e) => setFilter(i, { field: e.target.value })}>
                    <option value="">field…</option>
                    {fields.dimensions.map((d) => <option key={d.name}>{d.name}</option>)}
                  </select>
                  <input
                    className={`${sel} w-1/2`}
                    placeholder="equals"
                    value={f.value}
                    onChange={(e) => setFilter(i, { value: e.target.value })}
                  />
                  <button className="text-gray-500 hover:text-red-400" onClick={() => setFilters(filters.filter((_, j) => j !== i))}>×</button>
                </div>
              ))}
              {filters.length < fields.limits.max_filters && (
                <button className="text-sm text-blue-400" onClick={() => setFilters([...filters, { field: "", value: "" }])}>
                  + Add filter
                </button>
              )}
            </div>
          </div>

          <div className="min-w-0">
            {widget === "stat" ? (
              <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
                <StatCard label={title} value={loading ? "…" : fmtCompact(grand)} loading={loading} />
              </div>
            ) : (
              <Chart title={title} loading={loading} empty={empty} height={360}>
                {widget === "pie" ? (
                  <PieChart>
                    <Pie data={totals} dataKey="value" nameKey="name" outerRadius={130} label>
                      {totals.map((_, i) => <Cell key={i} fill={CHART_COLORS[i % CHART_COLORS.length]} />)}
                    </Pie>
                    <Tooltip {...tooltipStyle} />
                    <Legend />
                  </PieChart>
                ) : widget === "bar" ? (
                  <BarChart data={totals}>
                    <CartesianGrid stroke="#374151" strokeDasharray="3 3" />
                    <XAxis dataKey="name" {...axisProps} />
                    <YAxis {...axisProps} />
                    <Tooltip {...tooltipStyle} />
                    <Bar dataKey="value" fill={CHART_COLORS[0]} />
                  </BarChart>
                ) : widget === "area" ? (
                  <AreaChart data={timeData}>
                    <CartesianGrid stroke="#374151" strokeDasharray="3 3" />
                    <XAxis dataKey="label" {...axisProps} />
                    <YAxis {...axisProps} />
                    <Tooltip {...tooltipStyle} />
                    <Legend />
                    {keys.map((k, i) => (
                      <Area key={k} dataKey={k} stackId="1" stroke={CHART_COLORS[i % CHART_COLORS.length]} fill={CHART_COLORS[i % CHART_COLORS.length]} fillOpacity={0.4} />
                    ))}
                  </AreaChart>
                ) : (
                  <LineChart data={timeData}>
                    <CartesianGrid stroke="#374151" strokeDasharray="3 3" />
                    <XAxis dataKey="label" {...axisProps} />
                    <YAxis {...axisProps} />
                    <Tooltip {...tooltipStyle} />
                    <Legend />
                    {keys.map((k, i) => (
                      <Line key={k} dataKey={k} dot={false} stroke={CHART_COLORS[i % CHART_COLORS.length]} />
                    ))}
                  </LineChart>
                )}
              </Chart>
            )}
            {result?.truncated && (
              <p className="mt-2 text-xs text-amber-400">Showing the top {series.length} series.</p>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
