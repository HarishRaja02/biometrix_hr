# hr_analytics_core.py

import pandas as pd
from typing import Dict, List, Optional, Tuple, Any
from collections import defaultdict
from datetime import datetime, time, timedelta
import numpy as np
import os
import logging
import json
import re 
from groq import Groq

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# --- 1. CORE LOGIC & CONFIGURATION ---

# Constants (reused from Streamlit app)
STATUS_LABELS = ["EL", "Comp Off", "WFH", "Sick Leave", "Remote Office", "NE", "Leave", "Week off", "Week Off", "Night Shift", "Office", "Absent"]
COLORS = {
    "EL": "#FF6384", "Comp Off": "#36A2EB", "WFH": "#FFCE56", "Sick Leave": "#4BC0C0",
    "Remote Office": "#9966FF", "NE": "#FF9F40", "Leave": "#FF6384", "Week off": "#36A2EB",
    "Week Off": "#36A2EB", "Night Shift": "#9966FF", "Office": "#4BC0C0", "Absent": "#CCCCCC"
}
GROQ_MODEL = "llama-3.3-70b-versatile" 

# --- Groq Client Initialization ---
# FIX: Using the provided API key directly
groq_api_key = os.getenv("GROQ_API_KEY")

    
try:
    groq_client = Groq(api_key=groq_api_key)
    logger.info("Groq client initialized successfully.")
except Exception as e:
    logger.error(f"Failed to initialize Groq client in core file: {str(e)}")
    groq_client = None

# --- AI Prompts (reused from Streamlit app) ---

SYSTEM_PROMPT = """
You are a smart HR analytics assistant analyzing employee attendance data. You will receive:
1. Summary of each employee's attendance type counts
2. Their day-by-day attendance sequence
3. Daily attendance timeline with working hours

Generate exactly 5 insightful, data-driven questions based on patterns, anomalies, or comparisons.
Each question must be specific, non-obvious, and answerable from the data.
Answers should be concise and directly derived from the data.

Format strictly as:
Question: [concise question]
Answer: [specific answer based only on the data]
"""

QUESTION_ANSWER_PROMPT = """
You are an HR analytics expert analyzing employee attendance data. A user has asked a question about the data:

Question: {question}

Here is the relevant data:
{data}

Provide a detailed, data-driven answer to the question. Include specific numbers and percentages where relevant.
Explain any patterns or anomalies you notice in the data.
Keep your response professional and concise (2-3 paragraphs maximum).
"""

# --- Helper Functions ---

def parse_time(time_str: str) -> Optional[time]:
    """Parse time string into time object."""
    if pd.isna(time_str) or time_str in ["-", ""]:
        return None
    try:
        if isinstance(time_str, str):
            time_str = str(time_str).strip()
            time_formats = ['%H:%M:%S', '%H:%M', '%I:%M %p', '%I:%M:%S %p']
            for fmt in time_formats:
                try:
                    return datetime.strptime(time_str, fmt).time()
                except ValueError:
                    continue
        elif isinstance(time_str, time):
            return time_str
        return None
    except ValueError:
        return None

def calculate_working_hours(time_in: Optional[time], time_out: Optional[time]) -> float:
    """Calculate working hours between time_in and time_out."""
    if not time_in or not time_out:
        return 0.0
    
    dt_start = datetime.combine(datetime.min.date(), time_in)
    dt_end = datetime.combine(datetime.min.date(), time_out)
    
    if dt_end < dt_start:
        dt_end += timedelta(days=1)
    
    total_duration = dt_end - dt_start
    total_hours = total_duration.total_seconds() / 3600
    
    return round(total_hours, 2)

# --- Core Data Processing ---
def process_attendance_data(df: pd.DataFrame) -> Tuple[Dict, Dict, Dict, Dict, Dict]:
    """
    Implements data melting (unpivoting) for wide format.
    Returns: result, sequence_dict, date_sequence_dict, timeline_dict, shift_map
    """
    logger.info("Processing attendance data...")
    result = defaultdict(lambda: defaultdict(int))
    sequence_dict = defaultdict(list)
    date_sequence_dict = defaultdict(list)
    timeline_dict = defaultdict(list)
    shift_map = {}
    
    # --- 1. Robust Data Cleaning and Initial Check ---
    df = df.dropna(how='all').reset_index(drop=True)
    df = df.loc[:, ~df.columns.astype(str).str.contains('^Unnamed')] 
    
    if df.empty or len(df.columns) == 0:
        return {}, {}, {}, {}, {} 

    # --- SHIFT-AWARE COLUMN HANDLING ---
    df.columns = df.columns.astype(str).str.strip()
    
    # Locate mandatory columns
    if 'Employee' not in df.columns:
        logger.error("Employee column not found.")
        return {}, {}, {}, {}, {} 
        
    shift_present = 'Shift' in df.columns

    # Determine starting column for time entries
    if shift_present:
        start_index = df.columns.get_loc('Shift') + 1
    else:
        start_index = df.columns.get_loc('Employee') + 1
    
    time_cols = df.columns[start_index:]
    name_col = 'Employee' 
    
    # Identify unique groups of "Time In/Time Out" columns
    paired_day_cols = []
    cols = list(time_cols)
    
    for i in range(0, len(cols) - 1, 2):
        in_col = cols[i]
        out_col = cols[i+1]
        
        # Robustly determine day/period label
        day_part_match = re.search(r'Day (\d+)', in_col, re.IGNORECASE)
        day_number = day_part_match.group(1) if day_part_match else str(i//2 + 1)
        day_period = f"Day {day_number}"
        
        # Check if the columns contain Time In/Out structure
        if ('In' in in_col and 'Out' in out_col) or ('Time In' in in_col and 'Time Out' in out_col):
            paired_day_cols.append((in_col, out_col, day_period))
        
    if not paired_day_cols:
         logger.warning("No valid 'Time In'/'Time Out' columns found for processing.")
         return {}, {}, {}, {}, {}

    # 2. Iterate over employees and generate the timeline (melting)
    for idx, row in df.iterrows():
        name = row[name_col]
        if pd.isna(name) or name == name_col:
            continue
        
        # Capture Shift information
        if shift_present:
            shift_map[name] = str(row['Shift']).strip() if not pd.isna(row['Shift']) else "No Shift"
        else:
            shift_map[name] = "No Shift"
        
        employee_timeline = []
        result[name] = defaultdict(int)

        for i, (in_col, out_col, day_period) in enumerate(paired_day_cols):
            time_in_val = row.get(in_col)
            time_out_val = row.get(out_col)
            
            time_in_str = str(time_in_val).strip() if not pd.isna(time_in_val) else "-"
            time_out_str = str(time_out_val).strip() if not pd.isna(time_out_val) else "-"
            
            time_in = parse_time(time_in_str)
            time_out = parse_time(time_out_str)
            
            status = "Absent"
            working_hours = 0.0
            
            # Logic to determine status
            if time_in_str in STATUS_LABELS and time_in_str == time_out_str:
                status = time_in_str
            elif time_in and time_out:
                status = "Office"
                working_hours = calculate_working_hours(time_in, time_out)
            elif time_in_str == 'NE' or time_out_str == 'NE':
                status = 'NE'
            # Status remains "Absent" otherwise
            
            # Create the final timeline entry
            timeline_entry = {
                "day": i + 1,
                "date_column": day_period, 
                "time_in": time_in.strftime("%H:%M:%S") if time_in else time_in_str,
                "time_out": time_out.strftime("%H:%M:%S") if time_out else time_out_str,
                "status": status,
                "working_hours": working_hours
            }
            employee_timeline.append(timeline_entry)
            
            # Populate the result dictionaries
            result[name][status] += 1
            sequence_dict[name].append(status)
            date_sequence_dict[name].append((timeline_entry["date_column"], status))
        
        timeline_dict[name] = employee_timeline
        
    logger.info(f"Processed data for {len(result)} employees")
    return dict(result), dict(sequence_dict), dict(date_sequence_dict), dict(timeline_dict), shift_map

# --- AI Functions (Rest of AI logic unchanged) ---

def generate_insights(text_chunks: List[str]) -> List[Dict[str, str]]:
    """Generate questions and answers using Groq API."""
    if not groq_client:
        return [{"question": "AI Assistant is disabled.", "answer": "The Groq client failed to initialize.", "id": "qa-0"}]
        
    logger.info(f"Generating insights using model: {GROQ_MODEL}...")
    try:
        summary_snippet = "\n".join(text_chunks)[:3000]
        question_prompt = (
            "Analyze this employee attendance data and generate 5 insightful HR questions:\n\n"
            f"{summary_snippet}\n\n"
            "Focus on patterns, anomalies, consecutive leaves, frequent absences, "
            "or comparisons between employees."
        )
        
        response = groq_client.chat.completions.create(
            model=GROQ_MODEL, 
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": question_prompt}
            ],
            temperature=0.3
        )
        
        qa_pairs = []
        current_question = None
        content = response.choices[0].message.content
        
        for line in content.split('\n'):
            if line.startswith('Question:'):
                current_question = line.replace('Question:', '').strip()
            elif line.startswith('Answer:') and current_question:
                answer = line.replace('Answer:', '').strip()
                qa_pairs.append({
                    "question": current_question,
                    "answer": answer,
                    "id": f"qa-{len(qa_pairs)}"
                })
                current_question = None
        
        logger.info(f"Generated {len(qa_pairs)} insights")
        return qa_pairs
    
    except Exception as e:
        logger.error(f"Failed to generate insights: {str(e)}")
        return []

def ask_question_logic(question: str, data: Dict[str, Any]):
    """Provides a data-driven answer to a custom question using Groq API."""
    if not groq_client:
        return "AI Assistant is disabled. Please check your Groq API key."
        
    logger.info(f"Received question: {question}")
    
    data_summary = []
    # Build a text summary of all employee data (counts, sequences, timelines)
    for name, emp_data in data.items():
        total_days = sum(emp_data['counts'].values()) if emp_data['counts'] else 1
        percentages = {k: round((v / total_days) * 100, 1) for k, v in emp_data['counts'].items()}
        
        count_percent_list = [
            f"- {status}: {count} days ({percentages.get(status, 0.0)}%)" 
            for status, count in emp_data['counts'].items()
        ]
        
        summary = f"{name}:\n" + "\n".join(count_percent_list)
        summary += f"\nAttendance sequence: {', '.join(emp_data['sequence'])[:200]}..." # Limit sequence length
        
        data_summary.append(summary)
    
    prompt = QUESTION_ANSWER_PROMPT.format(
        question=question,
        data="\n\n".join(data_summary)
    )
    
    try:
        response = groq_client.chat.completions.create(
            model=GROQ_MODEL, 
            messages=[
                {"role": "system", "content": "You are an HR analytics expert."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.2
        )
        
        answer = response.choices[0].message.content
        logger.info("Successfully generated answer to question")
        return answer
    
    except Exception as e:
        logger.error(f"Failed to answer question: {str(e)}")
        return f"Failed to generate answer: {str(e)}"

# --- RAG ADD-ON CORE FUNCTIONS (Unchanged) ---
def rag_groq_chat(messages: List[Dict[str, str]], model_override: Optional[str] = None, temperature: float = 0.2):
    """A helper to run Groq chat completions safely."""
    if not groq_client:
        return None
    try:
        model_name = model_override if model_override else GROQ_MODEL
        response = groq_client.chat.completions.create(
            model=model_name,
            messages=messages,
            temperature=temperature
        )
        return response
    except Exception as e:
        logger.error(f"Groq request failed in RAG core: {e}")
        return None

if __name__ == '__main__':
    print("Core logic file loaded successfully.")