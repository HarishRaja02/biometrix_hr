# telegram_bot.py (Text-Based UI)

import os
import io
import pandas as pd
import logging
from typing import Dict, Any, List
from telegram import Update, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.ext import (
    ApplicationBuilder, 
    ContextTypes, 
    CommandHandler, 
    MessageHandler, 
    filters,
    ConversationHandler
)

# --- 1. IMPORT CORE LOGIC ---
from hr_analytics_core import (
    process_attendance_data, 
    # Import other constants/functions as needed
)


# Set up logging for the bot
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# --- 2. BOT CONFIGURATION & CONSTANTS ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") # <<< REPLACE THIS TOKEN
API_DATA_KEY = "analytics_data" 

# Define conversation states
WAITING_FOR_FILE, SELECTING_SHIFT, SELECTING_EMPLOYEE = range(3)

# --- 3. TELEGRAM OUTPUT HELPER FUNCTIONS (Formatting Logic) ---

def calculate_total_leave(emp_data: Dict[str, Any]) -> int:
    """Replicates the leave counting logic for Telegram output."""
    leave_days = 0
    wfh_seen = 0
    comp_off_seen = 0

    for entry in emp_data.get("timeline", []):
        status = entry["status"]
        
        if status in ["EL", "Leave", "Sick Leave", "Remote Office", "NE", "Week off", "Week Off"]:
            leave_days += 1
        
        if status == "WFH":
            wfh_seen += 1
            if wfh_seen > 1: leave_days += 1
        
        if status == "Comp Off":
            comp_off_seen += 1
            if comp_off_seen > 1: leave_days += 1
            
    return leave_days

def format_employee_details(name: str, emp_data: Dict[str, Any]) -> str:
    """Formats the detailed employee output into Telegram-friendly Markdown."""
    
    total_days = len(emp_data.get("sequence", []))
    present_status = ["Office", "Present"]
    present_days = sum(v for k, v in emp_data["counts"].items() if k in present_status)
    leave_days = calculate_total_leave(emp_data)
    total_working_hours = sum(entry.get("working_hours", 0.0) for entry in emp_data.get("timeline", []))

    # --- Header Metrics ---
    detail_message = f"👤 **Attendance Details for {name}**\n"
    detail_message += f"• Shift: `{emp_data.get('shift', 'N/A')}`\n"
    detail_message += f"• Days Processed: `{total_days}`\n"
    detail_message += f"• Office/Present Days: `{present_days}`\n"
    detail_message += f"• **Total Leave (Adjusted):** `{leave_days}`\n"
    detail_message += f"• Total Working Hours: `{total_working_hours:.2f}h`\n"

    # --- Leave Breakdown & Sequence Snippet ---
    leave_data = {k: v for k, v in emp_data["counts"].items() if k not in ["Office", "Present", "Absent"]}
    if leave_data:
        detail_message += "\n**Leave Breakdown (Raw Count):**\n"
        for status, count in leave_data.items():
            if status in ["WFH", "Comp Off"] and count > 1:
                detail_message += f"  - {status}: {count} (❗ *Excessive*)\n"
            else:
                 detail_message += f"  - {status}: {count}\n"
            
    detail_message += "\n**Attendance Sequence (All Days Processed):**\n" 
    # --- REMOVE THE [:5] SLICE ---
    for i, entry in enumerate(emp_data.get('timeline', [])): 
        status = entry['status']
        if status == "Office": status_emoji = "🟢"
        elif status in ["EL", "Sick Leave", "Leave", "Absent"]: status_emoji = "🔴"
        elif status in ["WFH", "Comp Off", "Remote Office"]: status_emoji = "🟡"
        else: status_emoji = "⚫"
            
        detail_message += (f"{status_emoji} Day {entry['day']}: {status} | "
                           f"Hours: {entry['working_hours']:.2f}h\n")
        
    detail_message += "\n*Type /start to upload a new file.*"

    return detail_message


# --- 4. CONVERSATION HANDLERS ---

async def cancel_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancels the conversation and clears user data."""
    context.user_data.clear()
    await update.message.reply_text(
        'Conversation cancelled. Your data has been cleared. Type /start to begin again.',
        reply_markup=ReplyKeyboardRemove()
    )
    return ConversationHandler.END

async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Greets the user and asks for the Excel file."""
    context.user_data.clear() 
    await update.message.reply_text(
        "👋 Hello! I'm your HR Attendance Analytics Bot.\n\n"
        "**To begin, please upload the biometric attendance Excel/CSV file (.xlsx/.csv).**\n\n"
        "You can type /cancel at any time to restart.",
        parse_mode='Markdown',
        reply_markup=ReplyKeyboardRemove() # Clear any old keyboards
    )
    return WAITING_FOR_FILE

async def handle_file_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Downloads the file, processes it, and asks for the shift."""
    file_info = update.message.document
    
    file_name = file_info.file_name.lower()
    file_mime_type = file_info.mime_type
    
    is_xlsx = file_name.endswith('.xlsx') or 'spreadsheetml' in file_mime_type
    is_csv = file_name.endswith('.csv') or 'text/csv' in file_mime_type or file_mime_type == 'text/plain' 
    
    if not is_xlsx and not is_csv:
        await update.message.reply_text("Please upload a file in **Excel (.xlsx)** or **CSV (.csv)** format only.")
        return WAITING_FOR_FILE

    await update.message.reply_text("Processing file... this may take a moment. Please wait.")
    
    try:
        new_file = await context.bot.get_file(file_info.file_id) 
        file_stream = io.BytesIO()
        await new_file.download_to_memory(file_stream) 
        file_stream.seek(0)
        
        if is_xlsx:
            df = pd.read_excel(file_stream, header=1)
        elif is_csv:
            df = pd.read_csv(file_stream)
        
        df.columns = df.columns.astype(str).str.strip() 
        df = df.loc[:, ~df.columns.str.contains('^Unnamed')]
        
        result, sequence_dict, date_sequence_dict, timeline_dict, shift_map = process_attendance_data(df.copy())
        
        if not result:
            await update.message.reply_text("❌ Error: No valid employee records were found. Check the file structure.")
            return WAITING_FOR_FILE

        api_data = {
            "chart_data": {
                name: {
                    "counts": dict(counts), 
                    "sequence": sequence_dict[name], 
                    "timeline": timeline_dict.get(name, []),
                    "shift": shift_map.get(name, "Unspecified") 
                } for name, counts in result.items()
            }
        }
        
        context.user_data[API_DATA_KEY] = api_data
        
        shifts = sorted(list(set(shift_map.values())))
        # Filter out "Unspecified" if other shifts exist to prioritize clear categories
        valid_shifts = [s for s in shifts if s not in ["Unspecified", "Absent"]]
        if not valid_shifts:
            valid_shifts = ["Unspecified"] # Default if no shifts could be determined
            
        context.user_data['all_shifts'] = valid_shifts
        
        return await show_shifts_step(update, context) 

    except Exception as e:
        logger.error(f"File processing error: {e}")
        await update.message.reply_text(f"❌ A file processing error occurred. Please ensure the file is correctly formatted. Error details: {str(e)[:150]}.")
        return WAITING_FOR_FILE

async def show_shifts_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Presents shifts as a numbered list and asks the user to select the number."""
    shifts: List[str] = context.user_data.get('all_shifts', [])
    
    if not shifts:
         await update.effective_message.reply_text(
             "⚠️ **Warning:** No valid shifts were determined from the data. Type /start to restart.",
             parse_mode='Markdown',
             reply_markup=ReplyKeyboardRemove()
         )
         return ConversationHandler.END

    # Store a mapping of number to shift name for parsing input later
    shift_map = {str(i + 1): shift for i, shift in enumerate(shifts)}
    context.user_data['shift_map'] = shift_map

    # Build the numbered list message
    message = "✅ Data loaded successfully!\n\n**Which shift are you interested in?**\n"
    for i, shift in enumerate(shifts):
        message += f"{i + 1}. {shift}\n"
    
    message += "\n*Please reply with the corresponding number (e.g., 1).* "
    
    await update.effective_message.reply_text(
        message, 
        parse_mode='Markdown',
        reply_markup=ReplyKeyboardRemove() # Ensure no residual keyboards interfere
    )
    
    return SELECTING_SHIFT

async def select_shift_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Parses numeric input, maps it to a shift name, and displays employees."""
    user_input = update.message.text.strip()
    shift_map: Dict[str, str] = context.user_data.get('shift_map', {})
    all_shifts: List[str] = context.user_data.get('all_shifts', [])
    
    selected_shift = None

    if user_input.isdigit():
        # Input is a number (e.g., '1')
        selected_shift = shift_map.get(user_input)
    elif user_input in all_shifts:
        # Input is the shift name itself (e.g., 'Morning Shift')
        selected_shift = user_input
    
    if not selected_shift:
        await update.message.reply_text("❌ Invalid input. Please reply with the number of the shift (e.g., 1) or the shift name itself.")
        return SELECTING_SHIFT
        
    context.user_data['selected_shift'] = selected_shift
    
    return await show_employees_step(update, context)

async def show_employees_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Lists employees in the selected shift as a numbered list."""
    api_data = context.user_data.get(API_DATA_KEY, {})
    selected_shift = context.user_data.get('selected_shift', "Unspecified")

    # Filter employees
    employee_names = sorted([
        name for name, data in api_data["chart_data"].items() 
        if data.get('shift', "Unspecified") == selected_shift
    ])
    
    if not employee_names:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"No employees found in **{selected_shift}**. Type /start to upload a new file.",
            reply_markup=ReplyKeyboardRemove(),
            parse_mode='Markdown'
        )
        return ConversationHandler.END

    # Store a mapping of number to employee name for parsing input later
    employee_map = {str(i + 1): name for i, name in enumerate(employee_names)}
    context.user_data['employee_map'] = employee_map

    # Build the numbered list message
    message = f"Employees in **{selected_shift}** (Total: {len(employee_names)}):\n"
    for i, name in enumerate(employee_names):
        message += f"{i + 1}. {name}\n"
    
    message += "\n*Please reply with the employee's number (e.g., 1) or the employee's full name to view details.*"

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=message,
        parse_mode='Markdown',
        reply_markup=ReplyKeyboardRemove()
    )
    
    return SELECTING_EMPLOYEE

async def show_details_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Parses employee input (name or number) and shows the detailed analysis."""
    user_input = update.message.text.strip()
    employee_map: Dict[str, str] = context.user_data.get('employee_map', {})
    api_data = context.user_data.get(API_DATA_KEY, {})
    
    selected_employee = None

    if user_input.isdigit():
        # Input is a number (e.g., '1')
        selected_employee = employee_map.get(user_input)
    elif user_input in api_data["chart_data"]:
        # Input is the employee name itself
        selected_employee = user_input
    
    if not selected_employee:
        await update.message.reply_text("❌ Invalid employee selection. Please reply with the correct number or name.")
        return SELECTING_EMPLOYEE
        
    emp_data = api_data["chart_data"][selected_employee]
    
    detail_message = format_employee_details(selected_employee, emp_data)
    
    await update.message.reply_text(
        detail_message, 
        parse_mode='Markdown',
        reply_markup=ReplyKeyboardRemove()
    )
    
    # After showing details, loop back to the employee list for the same shift
    return await show_employees_step(update, context)


def main_bot() -> None:
    """Start the bot."""
    if TELEGRAM_BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
        logger.error("!!! FATAL: PLEASE REPLACE YOUR_TELEGRAM_BOT_TOKEN_HERE with your actual token !!!")
        return

    application = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    
    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("start", start_handler)],
        states={
            WAITING_FOR_FILE: [MessageHandler(filters.Document.ALL, handle_file_upload)],
            
            # Now expecting text/number input for shift selection
            SELECTING_SHIFT: [MessageHandler(filters.TEXT & ~filters.COMMAND, select_shift_handler)],
            
            # Now expecting text/number input for employee selection
            SELECTING_EMPLOYEE: [MessageHandler(filters.TEXT & ~filters.COMMAND, show_details_handler)],
        },
        fallbacks=[CommandHandler("cancel", cancel_handler)],
    )

    application.add_handler(conv_handler)
    
    logger.info("Bot is running. Press Ctrl+C to stop.")
    application.run_polling(poll_interval=1.0)


if __name__ == '__main__':
    main_bot()