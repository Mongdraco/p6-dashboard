
import streamlit as st
import pandas as pd
import io, re
from datetime import datetime, timedelta

st.set_page_config(page_title="P6 XER Dashboard", layout="wide")
st.title("Primavera P6 — XER Dashboard (Starter)")

# ----------------------------
# Settings (you can tweak these in the UI)
# ----------------------------
st.sidebar.header("Settings")
near_crit_material_days = st.sidebar.number_input("Near-Critical threshold (Materials/Equipment, days)", min_value=1, max_value=120, value=44)
critical_threshold_days = st.sidebar.number_input("Critical threshold (Total Float ≤ this many days)", min_value=-30, max_value=30, value=0)

# ----------------------------
# XER parser (generic, no external libs)
# ----------------------------
def parse_xer(file_bytes) -> dict:
    # Detect encoding lightly; assume Windows-1252 as common for P6 XER
    text = file_bytes.decode("Windows-1252", errors="ignore")
    parts = re.split(r"\r?\n%T\s+", text)
    tables = {}
    for part in parts[1:]:
        lines = part.strip().splitlines()
        if not lines:
            continue
        table_name = lines[0].strip()
        # find header line starting with %F
        header_idx = None
        for i, line in enumerate(lines[1:], start=1):
            if line.startswith("%F"):
                header_idx = i
                break
        if header_idx is None:
            continue
        headers = lines[header_idx][2:].split("\t")
        data_lines = []
        for ln in lines[header_idx+1:]:
            if ln.startswith("%E"):
                break
            if ln.startswith("%R"):
                ln = ln[2:]
            if ln.strip():
                data_lines.append(ln.split("\t"))
        # normalize rows
        maxlen = len(headers)
        rows = [(row + [""]*(maxlen-len(row)))[:maxlen] for row in data_lines]
        df = pd.DataFrame(rows, columns=headers)
        tables[table_name] = df
    return tables

def to_datetime(s):
    if not isinstance(s, str) or not s.strip():
        return None
    # P6 typically: YYYY-MM-DD HH:MM
    for fmt in ["%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y"]:
        try:
            return datetime.strptime(s.strip(), fmt)
        except:
            pass
    return None

def hours_to_days(x):
    try:
        v = float(x)
        # P6 stores float in hours; divide by 8 to get days
        return v / 8.0
    except:
        return None

uploaded = st.file_uploader("Upload a Primavera P6 .xer file", type=["xer"])

if uploaded:
    st.success(f"Loaded: {uploaded.name}")
    by = uploaded.read()
    tables = parse_xer(by)

    # expect these tables to exist in a P6 export
    TASK = tables.get("TASK", pd.DataFrame())
    PROJECT = tables.get("PROJECT", pd.DataFrame())
    TASKPRED = tables.get("TASKPRED", pd.DataFrame())
    ACTVTYPE = tables.get("ACTVTYPE", pd.DataFrame())
    ACTVCODE = tables.get("ACTVCODE", pd.DataFrame())
    TASKACTV = tables.get("TASKACTV", pd.DataFrame())

    # Convert key date fields
    date_cols_task = [c for c in TASK.columns if "date" in c]
    for c in date_cols_task:
        TASK[c] = TASK[c].apply(to_datetime)

    if not PROJECT.empty:
        for c in [c for c in PROJECT.columns if "date" in c]:
            PROJECT[c] = PROJECT[c].apply(to_datetime)

    # Identify the current project row (heuristic: the one with most tasks)
    proj_counts = TASK["proj_id"].value_counts(dropna=True)
    current_proj_id = proj_counts.index[0] if len(proj_counts) else (PROJECT["proj_id"].iloc[0] if not PROJECT.empty else None)
    proj_row = PROJECT[PROJECT["proj_id"] == current_proj_id].head(1) if current_proj_id else PROJECT.head(1)
    proj_name = proj_row["proj_short_name"].iloc[0] if not proj_row.empty and "proj_short_name" in proj_row.columns else "Project"

    st.subheader(f"Project: {proj_name}")

    # Data Date (fallback order)
    data_date = None
    for fld in ["apply_actuals_date","last_recalc_date","last_schedule_date","next_data_date","plan_start_date"]:
        if fld in proj_row.columns and pd.notna(proj_row[fld].iloc[0]):
            data_date = proj_row[fld].iloc[0]
            break

    # Identify code type "#NLS INT - MILE", codes MILESTONE and ROJ
    mile_type = ACTVTYPE[ACTVTYPE["actv_code_type"] == "#NLS INT - MILE"]
    mile_type_id = mile_type["actv_code_type_id"].iloc[0] if not mile_type.empty else None
    actv = ACTVCODE.merge(ACTVTYPE[["actv_code_type_id","actv_code_type"]], on="actv_code_type_id", how="left")
    mile_code_id = None
    roj_code_id = None
    if not actv.empty:
        mile_code = actv[(actv["actv_code_type"]=="#NLS INT - MILE") & (actv["actv_code_name"]=="MILESTONE")]
        roj_code  = actv[(actv["actv_code_type"]=="#NLS INT - MILE") & (actv["actv_code_name"]=="ROJ")]
        if not mile_code.empty:
            mile_code_id = mile_code["actv_code_id"].iloc[0]
        if not roj_code.empty:
            roj_code_id = roj_code["actv_code_id"].iloc[0]

    def tasks_with_code(code_id):
        if code_id is None or TASKACTV.empty:
            return TASK.iloc[0:0]
        tagged = TASKACTV[(TASKACTV["actv_code_id"] == code_id)]
        return TASK.merge(tagged[["task_id"]], on="task_id", how="inner")

    TASK_mile = tasks_with_code(mile_code_id)
    TASK_roj  = tasks_with_code(roj_code_id)

    # Construction Start / Final Completion (from milestones, by name heuristics)
    def get_milestone_date(df, name_contains, start_or_end="start"):
        if df.empty:
            return None
        mask = df["task_name"].str.contains(name_contains, case=False, na=False)
        sub = df[mask]
        if sub.empty:
            return None
        col_pref = "early_start_date" if start_or_end=="start" else "early_end_date"
        alt_pref = "target_start_date" if start_or_end=="start" else "target_end_date"
        if col_pref in sub.columns and pd.notna(sub[col_pref]).any():
            return sub[col_pref].min() if start_or_end=="start" else sub[col_pref].max()
        if alt_pref in sub.columns and pd.notna(sub[alt_pref]).any():
            return sub[alt_pref].min() if start_or_end=="start" else sub[alt_pref].max()
        # fallback to actuals
        col_act = "act_start_date" if start_or_end=="start" else "act_end_date"
        if col_act in sub.columns and pd.notna(sub[col_act]).any():
            return sub[col_act].min() if start_or_end=="start" else sub[col_act].max()
        return None

    construction_start = get_milestone_date(TASK_mile, "Start Construction", "start")
    final_completion   = get_milestone_date(TASK_mile, "Final Completion", "end")

    # % Complete by time window
    pct_complete = None
    if construction_start and final_completion and data_date:
        total_days = (final_completion - construction_start).days
        elapsed_days = (data_date - construction_start).days
        if total_days > 0:
            pct_complete = max(0.0, min(1.0, elapsed_days / total_days))

    # Activity counts
    activity_count = len(TASK)
    # Completed: status_code 'TK_Complete' or act_end_date not null
    completed = 0
    if "status_code" in TASK.columns:
        completed = (TASK["status_code"] == "TK_Complete").sum()
    if completed == 0 and "act_end_date" in TASK.columns:
        completed = TASK["act_end_date"].notna().sum()

    # Critical/near-critical (general): use total_float_hr_cnt
    def get_total_float_days(df):
        col = None
        for c in df.columns:
            if "total_float" in c:
                col = c
                break
        if col is None:
            return pd.Series(dtype=float)
        return df[col].apply(hours_to_days)

    tf_days_all = get_total_float_days(TASK)
    critical = (tf_days_all <= critical_threshold_days).sum() if not tf_days_all.empty else 0
    near_critical = ((tf_days_all > critical_threshold_days) & (tf_days_all <= 10)).sum() if not tf_days_all.empty else 0

    # Materials/ROJ near-critical (44 days)
    tf_days_roj = get_total_float_days(TASK_roj)
    roj_critical = (tf_days_roj <= 0).sum() if not tf_days_roj.empty else 0
    roj_near_critical = ((tf_days_roj > 0) & (tf_days_roj <= near_crit_material_days)).sum() if not tf_days_roj.empty else 0

    # KPI cards
    kpi1, kpi2, kpi3, kpi4, kpi5 = st.columns(5)
    kpi1.metric("# of Activities", f"{activity_count:,}")
    kpi2.metric("# of Completed", f"{int(completed):,}")
    kpi3.metric("# of Critical", f"{int(critical):,}")
    kpi4.metric("# of Near Critical", f"{int(near_critical):,}")
    if pct_complete is not None:
        kpi5.metric("% Complete", f"{pct_complete*100:0.1f}%")
    else:
        kpi5.metric("% Complete", "—")

    # Milestones table: show BL vs Update and Delta
    st.subheader("Milestones (from Activity Code: #NLS INT - MILE → MILESTONE)")
    if TASK_mile.empty:
        st.info("No milestones found with the specified Activity Code.")
    else:
        def pick(df, col):
            return df[col] if col in df.columns else pd.Series([None]*len(df))

        miles = pd.DataFrame({
            "Activity Name": TASK_mile["task_name"],
            "BL Finish": pick(TASK_mile,"target_end_date"),
            "Current Finish": pick(TASK_mile,"early_end_date")
        })
        miles["Δ (days)"] = (miles["Current Finish"] - miles["BL Finish"]).dt.days
        st.dataframe(miles.sort_values("Current Finish", na_position="last"))

    # ROJ table (basic)
    st.subheader("Material Required on Job (ROJ) — Activity Code: #NLS INT - MILE → ROJ")
    if TASK_roj.empty:
        st.info("No ROJ activities found with the specified Activity Code.")
    else:
        roj_df = TASK_roj.copy()
        # Show key fields
        show_cols = [c for c in ["task_name","early_end_date","early_start_date","total_float_hr_cnt","remain_drtn_hr_cnt","status_code"] if c in roj_df.columns]
        table = roj_df[show_cols].rename(columns={
            "task_name":"Description",
            "early_end_date":"Forecasted Delivery Date",
            "early_start_date":"Release/Need Date",
            "total_float_hr_cnt":"Total Float (hrs)",
            "remain_drtn_hr_cnt":"Remain Dur (hrs)"
        })
        # Add derived columns
        def classify_tf_hours(h):
            try:
                d = float(h)/8.0
            except:
                return ""
            if d <= 0:
                return "CRITICAL"
            if d <= near_crit_material_days:
                return "Near-Critical"
            return ""
        table["Criticality"] = table["Total Float (hrs)"].apply(classify_tf_hours)

        st.dataframe(table.sort_values("Forecasted Delivery Date", na_position="last"))

    # Lookahead (90 days from data_date)
    st.subheader("90-Day Lookahead")
    if data_date:
        horizon = data_date + timedelta(days=90)
        # tasks starting or finishing within next 90 days
        look = TASK[( (TASK.get("early_start_date").notna() if "early_start_date" in TASK.columns else False) & (TASK["early_start_date"]>=data_date) & (TASK["early_start_date"]<=horizon) ) | 
                    ( (TASK.get("early_end_date").notna() if "early_end_date" in TASK.columns else False) & (TASK["early_end_date"]>=data_date) & (TASK["early_end_date"]<=horizon) )]
        show = look[["task_name","early_start_date","early_end_date","wbs_id"]].copy() if not look.empty else pd.DataFrame()
        st.dataframe(show.sort_values(["early_start_date","early_end_date"], na_position="last"))
    else:
        st.info("Data Date not found; set in PROJECT or choose a different project in XER.")

    # Footer / debug toggles
    with st.expander("Debug: Raw Tables & Field Guide"):
        st.write("Tables loaded:", list(tables.keys()))
        st.write("PROJECT row:", proj_row)
        st.write("Milestone code IDs:", mile_code_id, "ROJ:", roj_code_id)
        st.write("Data Date used:", data_date)
else:
    st.info("Upload an XER to begin.")
