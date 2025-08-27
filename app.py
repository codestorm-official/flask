from flask import Flask, jsonify, request, send_file
import sqlite3
from flask_cors import CORS
from datetime import datetime, timedelta
from typing import Dict
import os

# Optional imports with fallbacks
try:
    from sheets_to_db_sync import LeaveRequestService
    GOOGLE_SHEETS_AVAILABLE = True
except ImportError:
    print("Warning: Google Sheets integration not available")
    LeaveRequestService = None
    GOOGLE_SHEETS_AVAILABLE = False

try:
    from check_zkt_id import generate_pdf_report
    PDF_REPORT_AVAILABLE = True
except ImportError:
    print("Warning: PDF report generation not available")
    generate_pdf_report = None
    PDF_REPORT_AVAILABLE = False

def get_date_range(start_date, end_date):
    """Generate a list of dates between start_date and end_date (inclusive)"""
    start = datetime.strptime(start_date, '%Y-%m-%d')
    end = datetime.strptime(end_date, '%Y-%m-%d')
    
    dates = []
    current = start
    while current <= end:
        dates.append(current.strftime('%Y-%m-%d'))
        current += timedelta(days=1)
    return dates

def format_date_with_weekday(date_str):
    """Format date as 'YYYY-MM-DD (Mon)'"""
    date_obj = datetime.strptime(date_str, '%Y-%m-%d')
    weekday = date_obj.strftime('%a')  # Get 3-letter weekday name
    return f"{date_str} ({weekday})"

app = Flask(__name__)
CORS(app)  # Enable CORS for all routes

@app.after_request
def after_request(response):
    response.headers.add('Access-Control-Allow-Origin', '*')
    response.headers.add('Access-Control-Allow-Headers', 'Content-Type,Authorization')
    response.headers.add('Access-Control-Allow-Methods', 'GET,PUT,POST,DELETE,OPTIONS')
    return response

def get_db_connection():
    # Use configurable database path, defaulting to attendance.db
    db_path = os.environ.get('DATABASE_PATH', 'attendance.db')

    # Ensure the database directory exists
    db_dir = os.path.dirname(db_path)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn

def calculate_worked_hours(row):
    # Calculate total worked hours from print pairs, skip incomplete pairs
    total_minutes = 0
    for i in range(1, 9, 2):
        in_col = f'print{i}'
        out_col = f'print{i+1}'
        in_time = row.get(in_col)
        out_time = row.get(out_col)
        if in_time and out_time:
            try:
                t_in = datetime.strptime(in_time, '%H:%M')
                t_out = datetime.strptime(out_time, '%H:%M')
                diff = (t_out - t_in).total_seconds() / 60
                if diff > 0:
                    total_minutes += diff
            except Exception:
                continue
    hours = int(total_minutes // 60)
    minutes = int(total_minutes % 60)
    return f"{hours:02d}:{minutes:02d}"

def get_working_days(start_date, end_date):
    days = []
    current = start_date
    while current <= end_date:
        days.append(current.strftime('%Y-%m-%d'))
        current += timedelta(days=1)
    return days

# Ensure employees table has location and unique (zkt_id, location)
def ensure_employees_table():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS employees (
            zkt_id INTEGER,
            location TEXT,
            name TEXT NOT NULL,
            PRIMARY KEY (zkt_id, location)
        )
    ''')
    conn.commit()
    conn.close()

# Ensure attendance table has location and unique (zkt_id, location, date)
def ensure_attendance_table():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS attendance (
            zkt_id INTEGER,
            location TEXT,
            date TEXT,
            print1 TEXT,
            print2 TEXT,
            print3 TEXT,
            print4 TEXT,
            print5 TEXT,
            print6 TEXT,
            print7 TEXT,
            print8 TEXT,
            PRIMARY KEY (zkt_id, location, date)
        )
    ''')
    conn.commit()
    conn.close()

def ensure_leave_requests_table():
    """Ensure the leave_requests table exists with the correct schema."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS leave_requests (
            zkt_id INTEGER,
            date TEXT,
            request_type TEXT,
            time TEXT,
            reason TEXT,
            PRIMARY KEY (zkt_id, date, request_type)
        )
    ''')
    conn.commit()
    conn.close()

# Ensure all required tables exist
ensure_employees_table()
ensure_attendance_table()
ensure_leave_requests_table()

def normalize_location(location):
    """Normalize location name to handle both short and full forms"""
    if not location:
        return location
        
    location = location.strip()
    location_mapping = {
        'r1': 'Raadha 1',
        'r2': 'Raadha 2',
        'r3': 'Raadha 3',
        'r4': 'Raadha 4',
        'fvm': 'FVM',
        'office': 'Office',
        'raadha 1': 'Raadha 1',
        'raadha 2': 'Raadha 2',
        'raadha 3': 'Raadha 3',
        'raadha 4': 'Raadha 4'
    }
    return location_mapping.get(location.lower(), location)

def sort_print_times(row):
    """Sort print times chronologically."""
    times = []
    for i in range(1, 9):
        t = row.get(f'print{i}')
        if t:
            times.append(t)
    times.sort()
    for i in range(1, 9):
        row[f'print{i}'] = times[i-1] if i-1 < len(times) else ''
    return row

def apply_time_amendments(row, amendments):
    """Apply time amendments to the attendance record."""
    if not amendments:
        return row
    
    for amend in amendments:
        if amend['type'] == 'amendment' and amend['time']:
            # Find next empty print slot
            for i in range(1, 9):
                if not row[f'print{i}']:
                    row[f'print{i}'] = amend['time']
                    break
            # Sort the times after adding the amendment
            row = sort_print_times(row)
    return row

def get_leave_data(start_date: str = None, end_date: str = None) -> Dict:
    """Get leave and amendment data from the database."""
    conn = get_db_connection()
    cursor = conn.cursor()
    
    query = """
        SELECT zkt_id, date, request_type, time, reason 
        FROM leave_requests
    """
    params = []
    
    if start_date and end_date:
        query += " WHERE date BETWEEN ? AND ?"
        params.extend([start_date, end_date])
    
    cursor.execute(query, params)
    leave_data = {}
    
    for row in cursor.fetchall():
        zkt_id = str(row['zkt_id'])
        date = row['date']
        key = (zkt_id, date)
        
        if row['request_type'] == 'time_amendment':
            leave_data.setdefault(key, []).append({
                'type': 'amendment',
                'time': row['time'],
                'reason': row['reason']
            })
        else:
            leave_data[key] = [{
                'type': 'leave',
                'leave_type': row['request_type'],
                'reason': row['reason']
            }]
    
    conn.close()
    return leave_data

def calculate_status(row):
    """Calculate status based on attendance records"""
    if any(row[f'print{i}'] for i in range(1, 9)):
        return 'Present'
    return 'Absent'

@app.route('/attendance')
def get_attendance():
    employee_id = request.args.get('zkt_id')
    location = request.args.get('location')
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')
    page = int(request.args.get('page', 1))
    page_size = int(request.args.get('page_size', 20))
    
    # Get leave and amendment data from database
    leave_data = get_leave_data(start_date, end_date)
    
    conn = get_db_connection()
    cursor = conn.cursor()
    query = """
        SELECT a.*, e.name, e.location as employee_location 
        FROM attendance a
        LEFT JOIN employees e ON a.zkt_id = e.zkt_id AND LOWER(a.location) = LOWER(e.location)
    """
    count_query = """
        SELECT COUNT(*) FROM attendance a
    """
    params = []
    where_clauses = []
    is_individual = employee_id and location
    is_location_only = location and not employee_id
    is_all = not employee_id and not location
    if employee_id and location:
        normalized_location = normalize_location(location)
        where_clauses.append("a.zkt_id = ? AND LOWER(a.location) = LOWER(?)")
        params.extend([employee_id, normalized_location])
    elif location:
        normalized_location = normalize_location(location)
        where_clauses.append("LOWER(a.location) = LOWER(?)")
        params.append(normalized_location)
    if start_date:
        where_clauses.append("a.date >= ?")
        params.append(start_date)
    if end_date:
        where_clauses.append("a.date <= ?")
        params.append(end_date)
    if where_clauses:
        query += " WHERE " + " AND ".join(where_clauses)
        count_query += " WHERE " + " AND ".join(where_clauses)
    query += " ORDER BY a.date DESC"
    offset = (page - 1) * page_size
    # For individual employee or location, generate missing dates as 'Absent'
    if (is_individual or is_location_only or is_all) and start_date and end_date:
        # Fetch all records for the filter (no LIMIT/OFFSET)
        cursor.execute(query, params)
        data = [dict(row) for row in cursor.fetchall()]
        for row in data:
            row = sort_print_times(row)
            row['worked_hours'] = calculate_worked_hours(row)
            # Ensure name is not None
            if row.get('name') is None:
                # Try to get the name from employees table
                cursor.execute("SELECT name FROM employees WHERE zkt_id = ? AND LOWER(location) = LOWER(?)", 
                             (row['zkt_id'], normalize_location(row['location'])))
                result = cursor.fetchone()
                if result:
                    row['name'] = result['name']
        # Use a new cursor for employees
        emp_cursor = conn.cursor()
        if is_individual:
            normalized_location = normalize_location(location)
            emp_cursor.execute("SELECT zkt_id, name, location FROM employees WHERE zkt_id=? AND LOWER(location)=LOWER(?)", (employee_id, normalized_location))
            employees = emp_cursor.fetchall()
        elif is_location_only:
            normalized_location = normalize_location(location)
            emp_cursor.execute("SELECT zkt_id, name, location FROM employees WHERE LOWER(location)=LOWER(?)", (normalized_location,))
            employees = emp_cursor.fetchall()
        else:  # is_all
            emp_cursor.execute("SELECT zkt_id, name, location FROM employees")
            employees = emp_cursor.fetchall()
        # Build a dict for fast lookup: {(zkt_id, location, date): row} using normalized values
        data_by_key = {
            (int(row['zkt_id']), normalize_location(row['location']), row['date']): row
            for row in data
        }
        all_days = get_working_days(datetime.strptime(start_date, '%Y-%m-%d'), datetime.strptime(end_date, '%Y-%m-%d'))
        full_data = []
        for emp in employees:
            for d in all_days:
                key = (int(emp['zkt_id']), normalize_location(emp['location']), d)
                leave_key = (str(emp['zkt_id']), d)
                
                if key in data_by_key:
                    row = data_by_key[key]
                    # Apply time amendments if any
                    if leave_key in leave_data:
                        amendments = [a for a in leave_data[leave_key] if a['type'] == 'amendment']
                        row = apply_time_amendments(row, amendments)
                    row['status'] = 'Present'
                    full_data.append(row)
                else:
                    absent_row = {
                        'date': d,
                        'location': emp['location'],
                        'name': emp['name'],
                        'worked_hours': '0',
                        'status': 'Absent',
                        'zkt_id': int(emp['zkt_id'])
                    }
                    for i in range(1, 9):
                        absent_row[f'print{i}'] = ''
                    
                    # Check for leave
                    if leave_key in leave_data:
                        leave_requests = [l for l in leave_data[leave_key] if l['type'] == 'leave']
                        if leave_requests:
                            absent_row['status'] = leave_requests[0]['leave_type']
                    
                    full_data.append(absent_row)
        # Sort by date descending, then by name
        full_data.sort(key=lambda x: (x['date'], x['name']), reverse=True)
        # Format date as DD-MM-YYYY (DDD) for display
        for row in full_data:
            try:
                dt = datetime.strptime(row['date'], '%Y-%m-%d')
                row['date'] = dt.strftime('%d-%m-%Y (%a)')
            except Exception:
                pass
        # Pagination
        total_records = len(full_data)
        paged_data = full_data[offset:offset+page_size]
        conn.close()
        return jsonify({
            'data': paged_data,
            'total_records': total_records,
            'page': page,
            'page_size': page_size
        })
    else:
        # Default: just return actual records (with LIMIT/OFFSET)
        query += f" LIMIT {page_size} OFFSET {offset}"
        cursor.execute(query, params)
        data = [dict(row) for row in cursor.fetchall()]
        for row in data:
            row = sort_print_times(row)
            row['worked_hours'] = calculate_worked_hours(row)
            # Apply time amendments if any
            leave_key = (str(row['zkt_id']), row['date'])
            if leave_key in leave_data:
                amendments = [a for a in leave_data[leave_key] if a['type'] == 'amendment']
                row = apply_time_amendments(row, amendments)
            # Ensure name is not None
            if row.get('name') is None:
                # Try to get the name from employees table
                cursor.execute("SELECT name FROM employees WHERE zkt_id = ? AND LOWER(location) = LOWER(?)", 
                             (row['zkt_id'], normalize_location(row['location'])))
                result = cursor.fetchone()
                if result:
                    row['name'] = result['name']
            try:
                dt = datetime.strptime(row['date'], '%Y-%m-%d')
                row['date'] = dt.strftime('%d-%m-%Y (%a)')
            except Exception:
                pass
        cursor.execute(count_query, params)
        total_records = cursor.fetchone()[0]
        conn.close()
        return jsonify({
            'data': data,
            'total_records': total_records,
            'page': page,
            'page_size': page_size
        })

@app.route('/employees')
def get_employees():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM employees ORDER BY location, name")
    data = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return jsonify(data)

@app.route('/add_employee', methods=['POST'])
def add_employee():
    data = request.get_json()
    zkt_id = data.get('zkt_id')
    name = data.get('name')
    location = data.get('location')
    
    if not zkt_id or not name or not location:
        return jsonify({'success': False, 'error': 'Missing required fields'}), 400
    
    try:
        # Normalize location name
        normalized_location = normalize_location(location)
        
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO employees (zkt_id, location, name)
            VALUES (?, ?, ?)
        """, (zkt_id, normalized_location, name))
        conn.commit()
        conn.close()
        return jsonify({'success': True})
    except sqlite3.IntegrityError:
        return jsonify({'success': False, 'error': 'Employee with this ZKT ID and location already exists'}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/edit_employee', methods=['POST'])
def edit_employee():
    data = request.get_json()
    zkt_id = data.get('zkt_id')
    name = data.get('name')
    location = data.get('location')
    
    if not zkt_id or not name or not location:
        return jsonify({'success': False, 'error': 'Missing required fields'}), 400
    
    try:
        # Normalize location name
        normalized_location = normalize_location(location)
        
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE employees 
            SET name = ?, location = ?
            WHERE zkt_id = ?
        """, (name, normalized_location, zkt_id))
        
        if cursor.rowcount == 0:
            conn.close()
            return jsonify({'success': False, 'error': 'Employee not found'}), 404
            
        conn.commit()
        conn.close()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/delete_employee', methods=['POST'])
def delete_employee():
    data = request.get_json()
    zkt_id = data.get('zkt_id')
    
    if not zkt_id:
        return jsonify({'success': False, 'error': 'Missing ZKT ID'}), 400
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM employees WHERE zkt_id = ?", (zkt_id,))
        
        if cursor.rowcount == 0:
            conn.close()
            return jsonify({'success': False, 'error': 'Employee not found'}), 404
            
        conn.commit()
        conn.close()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

def sanitize_filename(filename):
    """Remove invalid characters from filename"""
    # Replace invalid characters with underscore
    invalid_chars = '<>:"/\\|?*'
    for char in invalid_chars:
        filename = filename.replace(char, '_')
    return filename

@app.route('/export-pdf')
def export_pdf():
    temp_file = None
    try:
        employee_id = request.args.get('zkt_id')
        location = request.args.get('location')
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        
        if not all([start_date, end_date]):
            return jsonify({"error": "Start date and end date are required"}), 400
        
        # Normalize location
        if location:
            location = normalize_location(location)
        
        # Get attendance data using existing logic
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Get all required data in a single query
        query = """
            SELECT 
                a.date,
                a.print1, a.print2, a.print3, a.print4,
                a.print5, a.print6, a.print7, a.print8,
                e.name, e.location, e.zkt_id
            FROM employees e
            LEFT JOIN attendance a ON e.zkt_id = a.zkt_id 
                AND e.location = a.location
                AND a.date BETWEEN ? AND ?
            WHERE e.zkt_id = ? AND e.location = ?
            ORDER BY a.date
        """
        params = [start_date, end_date, employee_id, location]
        
        cursor.execute(query, params)
        records = cursor.fetchall()
        
        if not records:
            return jsonify({"error": "Employee not found"}), 404
            
        # Get employee info from first record
        emp_info = {
            'name': records[0]['name'],
            'location': records[0]['location'],
            'zkt_id': records[0]['zkt_id']
        }
        
        # Create filename
        start_date_formatted = datetime.strptime(start_date, '%Y-%m-%d').strftime('%d%m%Y')
        end_date_formatted = datetime.strptime(end_date, '%Y-%m-%d').strftime('%d%m%Y')
        emp_name = sanitize_filename(emp_info['name'])
        emp_location = sanitize_filename(emp_info['location'])
        filename = f"Attendance_{emp_name}_{emp_location}_{start_date_formatted}_to_{end_date_formatted}.pdf"
        
        # Create a dictionary of existing records
        records_dict = {r['date']: dict(r) for r in records if r['date']}
        
        # Pre-calculate date range
        all_dates = get_date_range(start_date, end_date)
        
        # Create complete employee data including absent dates
        employee_data = []
        for date in all_dates:
            if date in records_dict:
                # Existing record
                row_dict = records_dict[date]
                row_dict['worked_hours'] = calculate_worked_hours(row_dict)
                row_dict['status'] = calculate_status(row_dict)
            else:
                # Create empty record for absent date
                row_dict = {
                    'date': date,
                    'name': emp_info['name'],
                    'location': emp_info['location'],
                    'zkt_id': emp_info['zkt_id'],
                    'print1': '', 'print2': '', 'print3': '', 'print4': '',
                    'print5': '', 'print6': '', 'print7': '', 'print8': '',
                    'worked_hours': '00:00',
                    'status': 'Absent'
                }
            
            # Format date with weekday
            row_dict['date'] = format_date_with_weekday(row_dict['date'])
            employee_data.append(row_dict)
        
        conn.close()
        
        # Generate PDF
        if not PDF_REPORT_AVAILABLE or generate_pdf_report is None:
            return jsonify({"error": "PDF generation not available"}), 500

        import tempfile
        temp_dir = tempfile.gettempdir()
        temp_file = os.path.join(temp_dir, filename)
        generate_pdf_report(employee_data, start_date, end_date, temp_file)
        
        return send_file(
            temp_file,
            as_attachment=True,
            download_name=filename,
            mimetype='application/pdf'
        )
        
    except Exception as e:
        print("Error:", str(e))  # Debug print
        return jsonify({"error": str(e)}), 500
        
    finally:
        # Clean up in the finally block
        try:
            if temp_file and os.path.exists(temp_file):
                os.close(os.open(temp_file, os.O_RDONLY))  # Close any open handles
                os.remove(temp_file)
        except Exception as e:
            print(f"Warning: Could not remove temporary file: {e}")

@app.route('/')
def serve_index():
    """Serve the main index.html page"""
    return send_file('index.html')

@app.route('/staff')
def serve_staff():
    """Serve the staff management page"""
    return send_file('staff.html')

@app.route('/<path:filename>')
def serve_static(filename):
    """Serve other static files like CSS, JS, images"""
    try:
        return send_file(filename)
    except FileNotFoundError:
        return jsonify({'error': 'File not found'}), 404

if __name__ == '__main__':
    # Get port from environment variable (Railway provides this)
    port = int(os.environ.get('PORT', 5000))

    # In production, disable debug and set host to 0.0.0.0
    debug_mode = os.environ.get('FLASK_ENV') == 'development'

    app.run(
        host='0.0.0.0',
        port=port,
        debug=debug_mode
    )
