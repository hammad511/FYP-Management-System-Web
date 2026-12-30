from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify, send_from_directory, g, make_response
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from flask_wtf.csrf import CSRFProtect, CSRFError, generate_csrf
from flask_socketio import SocketIO, emit, join_room, leave_room
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
import os
import time
from functools import wraps
import secrets
import datetime
from datetime import timedelta
from urllib.parse import urlparse

try:
    from .session_security import (
        encode_auth_token,
        decode_auth_token,
        extract_bearer_token,
        TAB_SESSION_DEFAULT_HOURS,
        TAB_SESSION_REMEMBER_HOURS,
        TAB_SESSION_IDLE_MINUTES,
    )
except ImportError:
    from session_security import (
        encode_auth_token,
        decode_auth_token,
        extract_bearer_token,
        TAB_SESSION_DEFAULT_HOURS,
        TAB_SESSION_REMEMBER_HOURS,
        TAB_SESSION_IDLE_MINUTES,
    )
try:
    from flask_mail import Mail, Message
except ImportError:
    Mail = None
    Message = None
try:
    from authlib.integrations.flask_client import OAuth
except ImportError:
    OAuth = None
import json
import requests
from sqlalchemy import inspect, text
from sqlalchemy import or_
from dotenv import load_dotenv
try:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address
except ImportError:
    Limiter = None
import logging

# Base directory of the project (parent of backend/)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))

# Load environment variables from .env file (project root)
load_dotenv(os.path.join(BASE_DIR, '.env'))

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, 'frontend', 'templates'),
    static_folder=os.path.join(BASE_DIR, 'frontend', 'static')
)
if os.environ.get('VERCEL'):
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
# Read from environment in production; allow a dev-only fallback for local runs.
_secret_key = os.environ.get('SECRET_KEY')
_is_dev = app.debug or os.environ.get('FLASK_ENV') == 'development'
if _secret_key:
    app.config['SECRET_KEY'] = _secret_key
elif _is_dev:
    app.config['SECRET_KEY'] = 'dev-secret-key-change-this-in-prod-982374923'
else:
    # Production without SECRET_KEY — generate a random one (sessions reset on restart)
    app.config['SECRET_KEY'] = secrets.token_hex(32)
    logging.warning('SECRET_KEY not set! Generated a random key. Set SECRET_KEY env var in production.')

# Initialize CSRF protection
app.config['WTF_CSRF_TIME_LIMIT'] = 86400  # 24 hours
csrf = CSRFProtect(app)

# Determine preferred async mode for Socket.IO
# Priority: eventlet > gevent > threading (always threading on Vercel serverless)
async_mode = 'threading'
if not os.environ.get('VERCEL'):
    try:
        import eventlet
        eventlet.monkey_patch()
        async_mode = 'eventlet'
        logging.info('✓ Using eventlet async_mode for SocketIO (production-recommended)')
    except ImportError:
        try:
            from gevent import monkey
            monkey.patch_all()
            async_mode = 'gevent'
            logging.info('✓ Using gevent async_mode for SocketIO')
        except ImportError:
            logging.warning('⚠ eventlet/gevent not installed; using threading async_mode (performance degraded)')

# Production CORS configuration
_is_production = os.environ.get('FLASK_ENV') == 'production'
_allowed_origins = os.environ.get('ALLOWED_ORIGINS', '*').split(',')

# Initialize WebSocket (SocketIO) for real-time updates
socketio = SocketIO(
    app,
    cors_allowed_origins=_allowed_origins,
    async_mode=async_mode,
    ping_interval=30,           # Send ping every 30 seconds
    ping_timeout=60,            # Wait 60 seconds for pong response
    engineio_logger=not _is_production,  # Disable verbose logging in production
    logger=not _is_production,
    max_http_buffer_size=1e6,   # 1MB max buffer
    async_handlers=True         # Handle events asynchronously
)
logging.info(f'[SocketIO] Async mode: {async_mode} | CORS origins: {_allowed_origins}')

# Render persistent disk path (must be defined before upload/DB config)
RENDER_DATA_DIR = os.environ.get('RENDER_DATA_DIR', '/opt/render/project/data')

# File upload configuration
if os.environ.get('RENDER'):
    UPLOAD_FOLDER = os.path.join(RENDER_DATA_DIR, 'uploads')
elif os.environ.get('VERCEL'):
    UPLOAD_FOLDER = '/tmp/uploads'
else:
    UPLOAD_FOLDER = os.path.join(BACKEND_DIR, 'uploads')
ALLOWED_EXTENSIONS = {'pdf', 'doc', 'docx', 'ppt', 'pptx', 'xls', 'xlsx', 'txt', 'zip', 'rar', 'png', 'jpg', 'jpeg'}
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB max upload size
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS
# Database configuration
# Priority: DATABASE_URL env var (Supabase/PostgreSQL) > SQLite fallback
_database_url = os.environ.get('DATABASE_URL')
if _database_url:
    # Supabase / external PostgreSQL
    # Fix Heroku/Supabase URI scheme: postgres:// → postgresql://
    if _database_url.startswith('postgres://'):
        _database_url = _database_url.replace('postgres://', 'postgresql://', 1)
    # Use pg8000 pure-Python driver on Vercel (no libpq available)
    # On Render/other servers, try psycopg2 first (faster), fall back to pg8000
    if os.environ.get('VERCEL'):
        if _database_url.startswith('postgresql://') and '+' not in _database_url.split('://')[0]:
            _database_url = _database_url.replace('postgresql://', 'postgresql+pg8000://', 1)
    else:
        # Try psycopg2 first; if not available, use pg8000
        try:
            import psycopg2
            # psycopg2 is available, keep default driver
        except ImportError:
            if _database_url.startswith('postgresql://') and '+' not in _database_url.split('://')[0]:
                _database_url = _database_url.replace('postgresql://', 'postgresql+pg8000://', 1)
    # Strip query parameters unsupported by pg8000 (SSL is configured via ssl_context below)
    if 'pg8000' in _database_url and '?' in _database_url:
        from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
        _parts = urlsplit(_database_url)
        _unsupported = {'sslmode', 'channel_binding', 'supa', 'pgbouncer', 'connect_timeout'}
        _filtered_qs = [(k, v) for k, v in parse_qsl(_parts.query) if k.lower() not in _unsupported]
        _database_url = urlunsplit((_parts.scheme, _parts.netloc, _parts.path, urlencode(_filtered_qs), _parts.fragment))
    app.config['SQLALCHEMY_DATABASE_URI'] = _database_url
elif os.environ.get('RENDER'):
    db_path = os.path.join(RENDER_DATA_DIR, 'fyp.db')
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'
elif os.environ.get('VERCEL'):
    _sqlite_path = '/tmp/fyp.db'
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{_sqlite_path}'
else:
    # Use absolute path for SQLite so it's consistent regardless of working directory
    _sqlite_path = os.path.join(BACKEND_DIR, 'instance', 'fyp.db')
    os.makedirs(os.path.dirname(_sqlite_path), exist_ok=True)
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{_sqlite_path}'

app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# Rate limiter — protects login, signup, and password reset from brute force
if Limiter:
    limiter = Limiter(get_remote_address, app=app, default_limits=[], storage_uri='memory://')
else:
    limiter = None

def rate_limit(limit_string, **kwargs):
    """Apply rate limiting if flask-limiter is available, otherwise no-op."""
    if limiter:
        return limiter.limit(limit_string, **kwargs)
    def noop(f):
        return f
    return noop

# Database connection settings
_engine_opts = {'pool_pre_ping': True}
if 'sqlite' in app.config.get('SQLALCHEMY_DATABASE_URI', ''):
    _engine_opts['connect_args'] = {'check_same_thread': False}
else:
    # PostgreSQL connection pool settings
    _engine_opts['pool_size'] = 5
    _engine_opts['max_overflow'] = 10
    _engine_opts['pool_recycle'] = 300
    # SSL for cloud-hosted PostgreSQL (Supabase)
    _db_uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
    if 'pg8000' in _db_uri:
        import ssl as _ssl
        _ssl_ctx = _ssl.create_default_context()
        _ssl_ctx.check_hostname = False
        _ssl_ctx.verify_mode = _ssl.CERT_NONE
        _engine_opts['connect_args'] = {'ssl_context': _ssl_ctx}
    else:
        # psycopg2 uses sslmode parameter
        _engine_opts['connect_args'] = {'sslmode': 'require'}
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = _engine_opts

# Security configuration for session cookies
# Secure cookies in production (HTTPS), allow HTTP for local dev.
app.config['SESSION_COOKIE_SECURE'] = not _is_dev
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

# Allow OAuth over HTTP for local testing
if app.debug or os.environ.get('FLASK_ENV') == 'development':
    os.environ['OAUTHLIB_INSECURE_TRANSPORT'] = '1'
    print("[INFO] OAuth insecure transport enabled for local development")

# Email configuration
app.config['MAIL_SERVER'] = os.environ.get('MAIL_SERVER', 'smtp.gmail.com')
app.config['MAIL_PORT'] = int(os.environ.get('MAIL_PORT', '587'))
app.config['MAIL_USE_TLS'] = os.environ.get('MAIL_USE_TLS', 'true').lower() == 'true'
app.config['MAIL_USE_SSL'] = os.environ.get('MAIL_USE_SSL', 'false').lower() == 'true'
app.config['MAIL_USERNAME'] = os.environ.get('MAIL_USERNAME')
app.config['MAIL_PASSWORD'] = os.environ.get('MAIL_PASSWORD')
app.config['MAIL_DEFAULT_SENDER'] = os.environ.get(
    'MAIL_DEFAULT_SENDER',
    app.config['MAIL_USERNAME'] or 'no-reply@example.com'
)
app.config['MAIL_MAX_EMAILS'] = None
app.config['MAIL_ASCII_ATTACHMENTS'] = False
app.config['MAIL_SUPPRESS_SEND'] = not (
    app.config['MAIL_USERNAME'] and app.config['MAIL_PASSWORD']
)
app.config['MAIL_DEBUG'] = app.debug

# OAuth Configuration
# Load from environment variables (.env file or system environment)
app.config['GOOGLE_CLIENT_ID'] = os.environ.get('GOOGLE_CLIENT_ID', 'not-configured')
app.config['GOOGLE_CLIENT_SECRET'] = os.environ.get('GOOGLE_CLIENT_SECRET', 'not-configured')
app.config['GOOGLE_DISCOVERY_URL'] = 'https://accounts.google.com/.well-known/openid-configuration'

# Check if OAuth is properly configured
OAUTH_CONFIGURED = (app.config['GOOGLE_CLIENT_ID'] != 'not-configured' and 
                    app.config['GOOGLE_CLIENT_SECRET'] != 'not-configured')

# Initialize extensions
db = SQLAlchemy(app)
if Mail:
    mail = Mail(app)
else:
    mail = None
if OAuth:
    oauth = OAuth(app)
else:
    oauth = None

# Create a directory for storing email files
if os.environ.get('VERCEL'):
    EMAIL_DIR = '/tmp/emails'
else:
    EMAIL_DIR = os.path.join(BACKEND_DIR, 'emails')
os.makedirs(EMAIL_DIR, exist_ok=True)

# Helper function to send emails reliably
def send_email(to_email, subject, body, from_email=None):
    """
    Sends an email using multiple methods, falling back as needed.
    For development, it writes the email to a file.
    """
    if from_email is None:
        from_email = app.config['MAIL_DEFAULT_SENDER']
    
    email_content = {
        'to': to_email,
        'from': from_email,
        'subject': subject,
        'body': body,
        'timestamp': str(datetime.datetime.now())
    }
    
    # Always save to file (for logging purposes)
    filename = f"email_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{to_email.replace('@', '_').replace('.', '_')}.json"
    file_path = os.path.join(EMAIL_DIR, filename)
    
    with open(file_path, 'w') as f:
        json.dump(email_content, f, indent=4)
    
    print(f"Email saved to {file_path}")
    
    # Try to send using the Brevo/Sendinblue API (free tier)
    try:
        # Use the Brevo/Sendinblue API (formerly Sendinblue)
        api_url = "https://api.brevo.com/v3/smtp/email"
        
        # Note: You would need to sign up for a free Brevo account
        # and replace this API key with your own
        headers = {
            "accept": "application/json",
            "content-type": "application/json",
            "api-key": "YOUR_API_KEY_HERE"  # Replace with your actual API key
        }
        
        payload = {
            "sender": {"email": from_email, "name": "FYP Management System"},
            "to": [{"email": to_email}],
            "subject": subject,
            "htmlContent": body.replace('\n', '<br>')
        }
        
        # Only attempt to send via API if the API key is properly set
        if headers["api-key"] != "YOUR_API_KEY_HERE":
            response = requests.post(api_url, json=payload, headers=headers)
            if response.status_code == 201:
                print(f"Email sent successfully via Brevo API to {to_email}")
                return True, "Email sent via Brevo API"
            else:
                print(f"Brevo API error: {response.status_code} - {response.text}")
                # Fall back to Flask-Mail
        
    except Exception as e:
        print(f"Error with Brevo API: {str(e)}")
    
    # If we're in debug mode, don't attempt SMTP which will likely timeout
    if app.debug:
        return True, f"Email saved to file: {file_path}"
    
    # Try Flask-Mail as a last resort (production only)
    try:
        msg = Message(subject, recipients=[to_email], body=body, sender=from_email)
        mail.send(msg)
        return True, "Email sent via Flask-Mail"
    except Exception as e:
        error_msg = f"Flask-Mail error: {str(e)}"
        print(error_msg)
        return False, error_msg

# Test mail connection on startup if in debug mode
if app.debug and not os.environ.get('VERCEL'):
    with app.app_context():
        try:
            mail.connect()
            print("Mail server connection successful!")
        except Exception as e:
            print(f"Warning: Could not connect to mail server: {str(e)}")
            print("Password reset emails will not be sent, but the app will still function.")
            
# Setup Google OAuth (only if properly configured)
if OAUTH_CONFIGURED and oauth:
    try:
        google = oauth.register(
            name='google',
            client_id=app.config['GOOGLE_CLIENT_ID'],
            client_secret=app.config['GOOGLE_CLIENT_SECRET'],
            server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
            client_kwargs={'scope': 'openid email profile'}
        )
        print("[OK] Google OAuth properly configured")
    except Exception as e:
        print(f"[ERROR] Error initializing Google OAuth: {str(e)}")
        google = None
else:
    google = None
    if not OAUTH_CONFIGURED:
        print("[WARNING] Google OAuth not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET environment variables.")
        print("  See GOOGLE_OAUTH_SETUP.md for instructions.")

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'
# Disable shared-cookie session protection and remember-me cookies so Flask-Login
# always delegates straight to request_loader (Authorization: Bearer <token>).
login_manager.session_protection = None
app.config['REMEMBER_COOKIE_NAME'] = '__disabled_remember_cookie__'

# Register secure admin routes blueprint (if present)
try:
    from .admin_routes_secure import admin_blueprint
    app.register_blueprint(admin_blueprint, url_prefix='/admin')
    print('[OK] Registered admin_routes_secure blueprint at /admin')
except Exception as _e:
    # Non-fatal: the blueprint may not be present during incremental edits
    print(f"[INFO] admin_routes_secure blueprint not registered: {_e}")

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256))
    first_name = db.Column(db.String(50))
    last_name = db.Column(db.String(50))
    role = db.Column(db.String(20))
    google_id = db.Column(db.String(100), unique=True, nullable=True)
    reset_token = db.Column(db.String(100), nullable=True)
    reset_token_expiry = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=db.func.current_timestamp())

    # Extended profile fields
    department = db.Column(db.String(100))  # For Students/Supervisors/Cordinators
    section = db.Column(db.String(20))      # For Students
    batch = db.Column(db.String(20))        # For Students
    emp_id = db.Column(db.String(50))       # Optional for Supervisors/Cordinators
    program = db.Column(db.String(50))      # For Students (CS, IT, AI)
    semester = db.Column(db.String(20))     # For Students
    
    highest_degree = db.Column(db.String(50)) # For Supervisors
    specialization = db.Column(db.String(100)) # For Supervisors
    affiliation = db.Column(db.String(100))    # For Supervisors (NUTECH vs Other)
    other_affiliation = db.Column(db.String(100)) # For Supervisors

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        if not self.password_hash:
            return False
        return check_password_hash(self.password_hash, password)
        
    def generate_reset_token(self):
        self.reset_token = secrets.token_hex(16)
        self.reset_token_expiry = datetime.datetime.now() + datetime.timedelta(hours=1)
        db.session.commit()
        return self.reset_token
        
    def verify_reset_token(self, token):
        if self.reset_token != token:
            return False
        if datetime.datetime.now() > self.reset_token_expiry:
            return False
        return True
        
    def clear_reset_token(self):
        self.reset_token = None
        self.reset_token_expiry = None
        db.session.commit()

class LoginAttempt(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), nullable=False)
    success = db.Column(db.Boolean, default=False)
    ip_address = db.Column(db.String(50))
    user_agent = db.Column(db.String(255))
    timestamp = db.Column(db.DateTime, default=db.func.current_timestamp())
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    
    user = db.relationship('User', backref='login_attempts')
    
    def __repr__(self):
        return f"<LoginAttempt {self.email} at {self.timestamp}>"


class TabSession(db.Model):
    """Per-tab isolated authentication session backed by Bearer JWT (never shared cookies)."""
    __tablename__ = 'tab_session'
    id = db.Column(db.Integer, primary_key=True)
    jti = db.Column(db.String(64), unique=True, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False, index=True)
    role = db.Column(db.String(20), nullable=False)
    remember = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow, nullable=False)
    last_seen_at = db.Column(db.DateTime, default=datetime.datetime.utcnow, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    revoked = db.Column(db.Boolean, default=False, nullable=False)
    admin_reauth_at = db.Column(db.DateTime, nullable=True)
    ip_address = db.Column(db.String(64))
    user_agent = db.Column(db.String(255))

    user = db.relationship('User', backref=db.backref('tab_sessions', lazy='dynamic', cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<TabSession {self.jti[:8]} user={self.user_id} revoked={self.revoked}>"

class StudentGroup(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.String(10), unique=True, nullable=False)
    project_title = db.Column(db.String(200), nullable=False)
    project_description = db.Column(db.Text, nullable=True)
    supervisor_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    created_at = db.Column(db.DateTime, default=db.func.current_timestamp())
    updated_at = db.Column(db.DateTime, default=db.func.current_timestamp(), onupdate=db.func.current_timestamp())
    supervisor = db.relationship('User', backref='supervised_groups')
    remarks = db.relationship('Remark', backref='group', lazy='dynamic')
    
class ProjectStatus(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey('student_group.id'), nullable=False)
    teacher_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    status = db.Column(db.String(50), default='Pending')  # 'Pending', 'Accepted', 'Conditionally Accepted', 'Deferred'
    feedback = db.Column(db.Text, nullable=True)
    student_feedback = db.Column(db.Text, nullable=True)  # Brief feedback for students
    created_at = db.Column(db.DateTime, default=db.func.current_timestamp())
    updated_at = db.Column(db.DateTime, default=db.func.current_timestamp(), onupdate=db.func.current_timestamp())
    group = db.relationship('StudentGroup', backref='statuses')
    teacher = db.relationship('User', backref='project_statuses')

class ProjectProposal(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=False)
    major = db.Column(db.String(50), nullable=False)  # AI/ML, Cyber Security, Blockchain, Web Development, etc.
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)
    status = db.Column(db.String(20), default='Pending')  # 'Pending', 'Approved', 'Rejected'
    feedback = db.Column(db.Text)
    file_attachment = db.Column(db.String(300), nullable=True)  # Stores filename/path of uploaded file
    
    # Foreign Keys
    student_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    group_id = db.Column(db.Integer, db.ForeignKey('student_group.id'), nullable=True)  # Link to StudentGroup
    supervisor_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)  # Optional at first
    coordinator_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)  # Coordinator for approval
    admin_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    
    # Relationships
    student = db.relationship('User', foreign_keys=[student_id], backref='proposed_projects')
    group = db.relationship('StudentGroup', backref='proposals')
    supervisor = db.relationship('User', foreign_keys=[supervisor_id], backref='received_proposals')
    coordinator = db.relationship('User', foreign_keys=[coordinator_id], backref='coordinator_proposals')
    admin = db.relationship('User', foreign_keys=[admin_id], backref='reviewed_proposals')
    
    def __repr__(self):
        return f"Proposal: {self.title} by {self.student.first_name} {self.student.last_name}"

class ProjectMilestone(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text)
    due_date = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(20), default='Pending')  # 'Pending', 'Completed', 'Late'
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    
    # Foreign Keys
    group_id = db.Column(db.Integer, db.ForeignKey('student_group.id'), nullable=False)
    
    # Relationships
    group = db.relationship('StudentGroup', backref='milestones')
    
    def __repr__(self):
        return f"Milestone: {self.title} for Group: {self.group.group_id}"

class ProjectDetails(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    description = db.Column(db.Text)
    major = db.Column(db.String(50))  # AI/ML, Cyber Security, Blockchain, Web Development, etc.
    progress = db.Column(db.Integer, default=0)  # Percentage of completion
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)
    
    # Foreign Keys
    group_id = db.Column(db.Integer, db.ForeignKey('student_group.id'), nullable=False, unique=True)
    
    # Relationships
    group = db.relationship('StudentGroup', backref=db.backref('details', uselist=False))
    
    def __repr__(self):
        return f"Details for Group: {self.group.group_id}"

class Notification(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    message = db.Column(db.Text, nullable=False)
    notification_type = db.Column(db.String(50))
    is_read = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    
    user = db.relationship('User', backref='notifications')
    
class Remark(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    content = db.Column(db.Text, nullable=False)
    timestamp = db.Column(db.DateTime, nullable=False, default=db.func.current_timestamp())
    teacher_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    group_id = db.Column(db.Integer, db.ForeignKey('student_group.id'), nullable=False)
    student_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)  # NULL = whole group, set = specific student
    teacher = db.relationship('User', foreign_keys=[teacher_id])
    student = db.relationship('User', foreign_keys=[student_id])

class RemarkResponse(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    content = db.Column(db.Text, nullable=False)
    timestamp = db.Column(db.DateTime, nullable=False, default=db.func.current_timestamp())
    remark_id = db.Column(db.Integer, db.ForeignKey('remark.id'), nullable=False)
    responder_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)

    remark = db.relationship('Remark', backref='responses')
    responder = db.relationship('User', foreign_keys=[responder_id], backref='remark_responses')

class GroupMember(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    group_id = db.Column(db.Integer, db.ForeignKey('student_group.id'), nullable=False)
    is_leader = db.Column(db.Boolean, default=False, nullable=False)
    user = db.relationship('User', backref='group_memberships')
    group = db.relationship('StudentGroup', backref='members')

# Scheduling Models
class TimeSlot(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    day = db.Column(db.String(10), nullable=False)  # Monday, Tuesday, etc.
    start_time = db.Column(db.String(10), nullable=False)  # HH:MM format
    end_time = db.Column(db.String(10), nullable=False)  # HH:MM format
    created_at = db.Column(db.DateTime, default=db.func.current_timestamp())
    
    # Relationships
    teacher_schedules = db.relationship('TeacherSchedule', backref='time_slot', lazy='dynamic')
    room_schedules = db.relationship('RoomSchedule', backref='time_slot', lazy='dynamic')
    
    def __repr__(self):
        return f"{self.day} {self.start_time}-{self.end_time}"

class Room(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(20), nullable=False, unique=True)  # HL1, HL2, etc.
    capacity = db.Column(db.Integer, default=30)
    description = db.Column(db.String(200))
    
    # Relationships
    schedules = db.relationship('RoomSchedule', backref='room', lazy='dynamic')
    
    def __repr__(self):
        return self.name

class TeacherSchedule(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    time_slot_id = db.Column(db.Integer, db.ForeignKey('time_slot.id'), nullable=False)
    group_id = db.Column(db.Integer, db.ForeignKey('student_group.id'), nullable=True)
    subject = db.Column(db.String(100))
    class_name = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=db.func.current_timestamp())
    
    # The teacher should be unique for each time slot (a teacher can't teach two classes at the same time)
    __table_args__ = (db.UniqueConstraint('teacher_id', 'time_slot_id', name='uix_teacher_timeslot'),)
    
    # Relationships
    teacher = db.relationship('User', backref='teaching_schedules')
    group = db.relationship('StudentGroup', backref='schedules')

class RoomSchedule(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('room.id'), nullable=False)
    time_slot_id = db.Column(db.Integer, db.ForeignKey('time_slot.id'), nullable=False)
    group_id = db.Column(db.Integer, db.ForeignKey('student_group.id'), nullable=True)
    class_name = db.Column(db.String(100))  # Name of the class/course
    created_at = db.Column(db.DateTime, default=db.func.current_timestamp())
    
    # Each room should have unique time slots (a room can't have two classes at the same time)
    __table_args__ = (db.UniqueConstraint('room_id', 'time_slot_id', name='uix_room_timeslot'),)
    
    # Relationships
    group = db.relationship('StudentGroup', backref='room_schedule_entries')

class Viva(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    scheduled_date = db.Column(db.Date, nullable=False)
    scheduled_time = db.Column(db.String(10), nullable=False)  # HH:MM format
    duration_minutes = db.Column(db.Integer, default=30)
    location = db.Column(db.String(100))
    status = db.Column(db.String(20), default='Scheduled')  # 'Scheduled', 'Completed', 'Cancelled'
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=db.func.current_timestamp())
    
    # Foreign Keys
    group_id = db.Column(db.Integer, db.ForeignKey('student_group.id'), nullable=False)
    teacher_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    
    # Relationships
    group = db.relationship('StudentGroup', backref='vivas')
    teacher = db.relationship('User', backref='assigned_vivas')
    
    def __repr__(self):
        return f"Viva for Group {self.group.group_id} on {self.scheduled_date} at {self.scheduled_time}"

class Submission(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    filename = db.Column(db.String(300), nullable=False)  # stored filename on disk
    original_filename = db.Column(db.String(300), nullable=False)  # original user filename
    file_size = db.Column(db.Integer, default=0)  # size in bytes
    file_type = db.Column(db.String(20))  # extension
    submission_type = db.Column(db.String(50), default='General')  # 'Proposal', 'Progress Report', 'Final Report', 'Code', 'Presentation', 'General'
    status = db.Column(db.String(20), default='Submitted')  # 'Submitted', 'Reviewed', 'Approved', 'Rejected'
    feedback = db.Column(db.Text, nullable=True)  # supervisor/cordinator feedback
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)

    # Foreign Keys
    student_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    group_id = db.Column(db.Integer, db.ForeignKey('student_group.id'), nullable=False)

    # Relationships
    student = db.relationship('User', backref='submissions')
    group = db.relationship('StudentGroup', backref='submissions')

    def __repr__(self):
        return f"Submission: {self.title} by Student {self.student_id}"

    @property
    def file_size_display(self):
        if self.file_size < 1024:
            return f"{self.file_size} B"
        elif self.file_size < 1024 * 1024:
            return f"{self.file_size / 1024:.1f} KB"
        else:
            return f"{self.file_size / (1024 * 1024):.1f} MB"

class AssignedWork(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    due_date = db.Column(db.Date, nullable=True)
    due_time = db.Column(db.String(8), nullable=True)
    file_attachment = db.Column(db.String(300), nullable=True)
    priority = db.Column(db.String(20), default='Medium')  # Low, Medium, High, Urgent
    work_type = db.Column(db.String(50), default='General')  # Task, Report, Presentation, Review, Code, Milestone, General
    status = db.Column(db.String(20), default='Pending')  # Pending, In Progress, Submitted, Completed, Overdue, Needs Revision
    student_response = db.Column(db.Text, nullable=True)  # student notes when marking done
    supervisor_comment = db.Column(db.Text, nullable=True)  # supervisor feedback/comment
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)

    # Foreign Keys
    group_id = db.Column(db.Integer, db.ForeignKey('student_group.id'), nullable=False)
    assigned_to = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)  # NULL = whole group
    assigned_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    submission_id = db.Column(db.Integer, db.ForeignKey('submission.id'), nullable=True)  # linked submission

    # Relationships
    group = db.relationship('StudentGroup', backref='assigned_works')
    student = db.relationship('User', foreign_keys=[assigned_to], backref='received_works')
    supervisor = db.relationship('User', foreign_keys=[assigned_by], backref='created_works')
    linked_submission = db.relationship('Submission', backref='assigned_work_ref')

    def __repr__(self):
        return f"AssignedWork: {self.title} for Group {self.group_id}"

    @property
    def is_overdue(self):
        if self.due_date and self.status not in ('Completed', 'Submitted'):
            return datetime.date.today() > self.due_date
        return False


class TeacherUsername(db.Model):
    """
    Stores cordinator/teacher usernames that can be used during registration.
    Allows pre-approval of teacher accounts.
    """
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(100), unique=True, nullable=False, index=True)
    is_used = db.Column(db.Boolean, default=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

    # Relationships
    user = db.relationship('User', backref='teacher_username_record')

    def __repr__(self):
        return f"TeacherUsername: {self.username} (used: {self.is_used})"


class Resource(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    category = db.Column(db.String(50), default='General')  # Guidelines, Template, Calendar, General
    filename = db.Column(db.String(300), nullable=False)  # stored filename on disk
    original_filename = db.Column(db.String(300), nullable=False)  # original upload name
    file_type = db.Column(db.String(20), nullable=True)  # pdf, doc, docx, xlsx, pptx, etc.
    file_size = db.Column(db.Integer, nullable=True)  # bytes
    uploaded_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

    uploader = db.relationship('User', backref='uploaded_resources')

    def __repr__(self):
        return f"Resource: {self.title} ({self.original_filename})"

    @property
    def file_size_display(self):
        if not self.file_size:
            return 'N/A'
        if self.file_size < 1024:
            return f"{self.file_size} B"
        elif self.file_size < 1024 * 1024:
            return f"{self.file_size / 1024:.1f} KB"
        else:
            return f"{self.file_size / (1024 * 1024):.1f} MB"

    @property
    def icon_class(self):
        icons = {
            'pdf': 'bi-file-earmark-pdf text-danger',
            'doc': 'bi-file-earmark-word text-primary',
            'docx': 'bi-file-earmark-word text-primary',
            'xls': 'bi-file-earmark-excel text-success',
            'xlsx': 'bi-file-earmark-excel text-success',
            'ppt': 'bi-file-earmark-ppt text-warning',
            'pptx': 'bi-file-earmark-ppt text-warning',
            'zip': 'bi-file-earmark-zip text-secondary',
            'rar': 'bi-file-earmark-zip text-secondary',
            'png': 'bi-file-earmark-image text-info',
            'jpg': 'bi-file-earmark-image text-info',
            'jpeg': 'bi-file-earmark-image text-info',
            'txt': 'bi-file-earmark-text text-muted',
        }
        return icons.get(self.file_type, 'bi-file-earmark text-secondary')


# ============================================
# AUDIT LOGGING MODEL
# ============================================

class AuditLog(db.Model):
    """
    Persistent audit log for tracking all admin actions.
    Used for security monitoring, compliance, and forensics.
    """
    id = db.Column(db.Integer, primary_key=True)
    admin_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    action = db.Column(db.String(50), nullable=False)  # e.g., CREATE_USER, DELETE_USER, CHANGE_ROLE
    resource_type = db.Column(db.String(50), nullable=True)  # e.g., 'user', 'project', 'group'
    resource_id = db.Column(db.String(50), nullable=True)  # ID of the affected resource
    target_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)  # For user-targeted actions
    ip_address = db.Column(db.String(50), nullable=True)
    user_agent = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(20), default='SUCCESS')  # SUCCESS or FAILED
    details = db.Column(db.Text, nullable=True)  # Additional context
    timestamp = db.Column(db.DateTime, default=datetime.datetime.utcnow, index=True)
    
    # Relationships
    admin = db.relationship('User', foreign_keys=[admin_id], backref='audit_logs_created')
    target_user = db.relationship('User', foreign_keys=[target_user_id], backref='audit_logs_targeted')
    
    def __repr__(self):
        return f"<AuditLog {self.action} by {self.admin_id} at {self.timestamp}>"
    
    def to_dict(self):
        """Convert audit log to dictionary for JSON serialization"""
        return {
            'id': self.id,
            'admin_id': self.admin_id,
            'admin_email': self.admin.email if self.admin else None,
            'action': self.action,
            'resource_type': self.resource_type,
            'resource_id': self.resource_id,
            'target_user_id': self.target_user_id,
            'ip_address': self.ip_address,
            'status': self.status,
            'timestamp': self.timestamp.isoformat() if self.timestamp else None,
            'details': self.details
        }


# ============================================
# DATA INTEGRITY VALIDATORS
# ============================================

from sqlalchemy import event

logger = logging.getLogger(__name__)

# Validate Remarks before insert
@event.listens_for(Remark, 'before_insert')
@event.listens_for(Remark, 'before_update')
def validate_remark_data(mapper, connection, target):
    """Validate remark data before saving to database"""
    if not target.content or len(str(target.content).strip()) == 0:
        raise ValueError("Remark content cannot be empty")
    if not target.teacher_id:
        raise ValueError("Remark must be assigned to a teacher")
    if not target.group_id:
        raise ValueError("Remark must be assigned to a group")
    # Verify teacher exists
    teacher = User.query.get(target.teacher_id)
    if not teacher:
        raise ValueError(f"Teacher with ID {target.teacher_id} does not exist")
    # Verify group exists
    group = StudentGroup.query.get(target.group_id)
    if not group:
        raise ValueError(f"StudentGroup with ID {target.group_id} does not exist")

# Validate TeacherSchedule before insert
@event.listens_for(TeacherSchedule, 'before_insert')
@event.listens_for(TeacherSchedule, 'before_update')
def validate_teacher_schedule(mapper, connection, target):
    """Validate teacher schedule data before saving"""
    if not target.teacher_id:
        raise ValueError("Schedule must be assigned to a teacher")
    if not target.time_slot_id:
        raise ValueError("Schedule must have a time slot")
    # Verify teacher exists
    teacher = User.query.get(target.teacher_id)
    if not teacher:
        raise ValueError(f"Teacher with ID {target.teacher_id} does not exist")
    # Verify time slot exists
    slot = TimeSlot.query.get(target.time_slot_id)
    if not slot:
        raise ValueError(f"TimeSlot with ID {target.time_slot_id} does not exist")

# Validate RoomSchedule before insert
@event.listens_for(RoomSchedule, 'before_insert')
@event.listens_for(RoomSchedule, 'before_update')
def validate_room_schedule(mapper, connection, target):
    """Validate room schedule data before saving"""
    if not target.room_id:
        raise ValueError("Schedule must be assigned to a room")
    if not target.time_slot_id:
        raise ValueError("Schedule must have a time slot")
    # Verify room exists
    room = Room.query.get(target.room_id)
    if not room:
        raise ValueError(f"Room with ID {target.room_id} does not exist")
    # Verify time slot exists
    slot = TimeSlot.query.get(target.time_slot_id)
    if not slot:
        raise ValueError(f"TimeSlot with ID {target.time_slot_id} does not exist")

# Validate Viva before insert
@event.listens_for(Viva, 'before_insert')
@event.listens_for(Viva, 'before_update')
def validate_viva(mapper, connection, target):
    """Validate viva data before saving"""
    if not target.group_id:
        raise ValueError("Viva must be assigned to a group")
    if not target.teacher_id:
        raise ValueError("Viva must be assigned to a teacher")
    # Verify group exists
    group = StudentGroup.query.get(target.group_id)
    if not group:
        raise ValueError(f"StudentGroup with ID {target.group_id} does not exist")
    # Verify teacher exists
    teacher = User.query.get(target.teacher_id)
    if not teacher:
        raise ValueError(f"Teacher with ID {target.teacher_id} does not exist")

# Database integrity check helper
def verify_data_integrity():
    """Perform comprehensive data integrity check"""
    issues = []
    
    # Check Remarks
    for remark in Remark.query.all():
        if not User.query.get(remark.teacher_id):
            issues.append(f"Remark {remark.id}: Invalid teacher_id {remark.teacher_id}")
        if not StudentGroup.query.get(remark.group_id):
            issues.append(f"Remark {remark.id}: Invalid group_id {remark.group_id}")
    
    # Check TeacherSchedule
    for ts in TeacherSchedule.query.all():
        if not User.query.get(ts.teacher_id):
            issues.append(f"TeacherSchedule {ts.id}: Invalid teacher_id {ts.teacher_id}")
        if not TimeSlot.query.get(ts.time_slot_id):
            issues.append(f"TeacherSchedule {ts.id}: Invalid time_slot_id {ts.time_slot_id}")
    
    # Check RoomSchedule
    for rs in RoomSchedule.query.all():
        if not Room.query.get(rs.room_id):
            issues.append(f"RoomSchedule {rs.id}: Invalid room_id {rs.room_id}")
        if not TimeSlot.query.get(rs.time_slot_id):
            issues.append(f"RoomSchedule {rs.id}: Invalid time_slot_id {rs.time_slot_id}")
    
    # Check StudentGroup
    for group in StudentGroup.query.all():
        if group.supervisor_id and not User.query.get(group.supervisor_id):
            issues.append(f"StudentGroup {group.id}: Invalid supervisor_id {group.supervisor_id}")
    
    # Check Viva
    for viva in Viva.query.all():
        if not StudentGroup.query.get(viva.group_id):
            issues.append(f"Viva {viva.id}: Invalid group_id {viva.group_id}")
        if not User.query.get(viva.teacher_id):
            issues.append(f"Viva {viva.id}: Invalid teacher_id {viva.teacher_id}")
    
    return issues

# ==================== Per-Tab Bearer Token Auth Helpers ====================

_LEGACY_AUTH_SESSION_KEYS = ('_user_id', '_fresh', '_id', '_remember', '_remember_seconds', 'admin_reauth_time')
_API_ONLY_PREFIXES = ('/api/', '/dashboard/update_data', '/admin/group_members/', '/admin/check-data-integrity')
_socket_tab_sessions = {}


def _get_role_dashboard_url(user):
    """Return the canonical dashboard URL for a user's role."""
    if not user:
        return url_for('index')
    if user.role == 'admin':
        return url_for('dashboard_admin')
    if user.role in ('cordinator', 'teacher'):
        return url_for('dashboard_cordinator')
    if user.role == 'supervisor':
        return url_for('dashboard_supervisor')
    if user.role == 'student':
        return url_for('dashboard_student')
    return url_for('index')


def _serialize_auth_user(user):
    return {
        'id': user.id,
        'email': user.email,
        'first_name': user.first_name,
        'last_name': user.last_name,
        'role': user.role,
        'department': user.department,
    }


def _expects_json_response(req=None):
    req = req or request
    if req.is_json:
        return True
    if req.headers.get('X-Tab-Auth-Load') == '1' or req.headers.get('X-Tab-Auth-Form') == '1':
        return False
    if req.headers.get('X-Requested-With') in ('XMLHttpRequest', 'fetch'):
        return True
    accept = (req.headers.get('Accept') or '').lower()
    if 'application/json' in accept and 'text/html' not in accept:
        return True
    if req.path.startswith(_API_ONLY_PREFIXES):
        return True
    return False


def create_tab_session_token(user, remember=False, ip_address=None, user_agent=None):
    """
    Create an isolated per-tab TabSession record and return (jwt_token, tab_session).
    Does NOT write any authentication cookie.
    """
    now = datetime.datetime.utcnow()
    lifetime_hours = TAB_SESSION_REMEMBER_HOURS if remember else TAB_SESSION_DEFAULT_HOURS
    expires_at = now + timedelta(hours=lifetime_hours)
    jti = secrets.token_hex(24)

    tab_session = TabSession(
        jti=jti,
        user_id=user.id,
        role=user.role,
        remember=bool(remember),
        created_at=now,
        last_seen_at=now,
        expires_at=expires_at,
        revoked=False,
        ip_address=(ip_address or '')[:64],
        user_agent=(user_agent or '')[:255],
    )
    db.session.add(tab_session)
    db.session.commit()

    now_ts = int(time.time())
    exp_ts = now_ts + int(lifetime_hours * 3600)
    payload = {
        'sub': str(user.id),
        'jti': jti,
        'role': user.role,
        'email': user.email,
        'iat': now_ts,
        'exp': exp_ts,
    }
    token = encode_auth_token(payload, app.config['SECRET_KEY'])
    return token, tab_session


def verify_tab_session_token(token, attach_to_g=True):
    """
    Verify a per-tab Bearer JWT against signature, expiration, active TabSession
    row (not revoked, not idle-timed-out), and current User role.
    """
    if not token:
        return None

    payload = decode_auth_token(token, app.config['SECRET_KEY'])
    if not payload:
        return None

    jti = payload.get('jti')
    sub = payload.get('sub')
    if not jti or not sub:
        return None

    try:
        user_id = int(sub)
    except (TypeError, ValueError):
        return None

    tab_session = TabSession.query.filter_by(jti=jti, user_id=user_id).first()
    if not tab_session or tab_session.revoked:
        return None

    now = datetime.datetime.utcnow()
    if tab_session.expires_at <= now:
        tab_session.revoked = True
        db.session.commit()
        return None

    # Enforce idle timeout on non-remembered sessions (preserving session_security checks)
    if not tab_session.remember and TAB_SESSION_IDLE_MINUTES > 0:
        if now - tab_session.last_seen_at > timedelta(minutes=TAB_SESSION_IDLE_MINUTES):
            tab_session.revoked = True
            db.session.commit()
            return None

    user = db.session.get(User, user_id)
    if not user:
        return None

    # Reject token if user's role changed since session creation
    user_role_norm = 'cordinator' if user.role == 'teacher' else user.role
    session_role_norm = 'cordinator' if tab_session.role == 'teacher' else tab_session.role
    if user_role_norm != session_role_norm:
        tab_session.revoked = True
        db.session.commit()
        return None

    # Throttle last_seen_at DB update to once per 60s to avoid write contention
    if (now - tab_session.last_seen_at) > timedelta(seconds=60):
        try:
            tab_session.last_seen_at = now
            db.session.commit()
        except Exception:
            db.session.rollback()

    if attach_to_g:
        g.tab_session = tab_session
        g.auth_token_payload = payload
        g.current_tab_user = user

    return user


def revoke_tab_session(token):
    """Revoke ONLY the TabSession identified by `token`, leaving all other tabs intact."""
    if not token:
        return False
    payload = decode_auth_token(token, app.config['SECRET_KEY'])
    if not payload or not payload.get('jti'):
        return False
    tab_session = TabSession.query.filter_by(jti=payload['jti']).first()
    if tab_session and not tab_session.revoked:
        tab_session.revoked = True
        db.session.commit()
        return True
    return False


@app.before_request
def authenticate_tab_session():
    """
    Auth middleware:
    1. Strip any legacy cookie-based Flask-Login markers so shared cookies can never
       authenticate or overwrite another tab (preserving csrf_token and _flashes).
    2. Read and verify Authorization: Bearer <token> first and cache on flask.g.
    """
    for legacy_key in _LEGACY_AUTH_SESSION_KEYS:
        if legacy_key in session:
            session.pop(legacy_key, None)

    g.tab_session = None
    g.auth_token_payload = None
    g.current_tab_user = None
    g.auth_token_invalid = False
    g._tab_auth_checked = True

    token = extract_bearer_token(request)
    if token:
        user = verify_tab_session_token(token, attach_to_g=True)
        if user is None:
            g.auth_token_invalid = True
            g._login_user = login_manager.anonymous_user()
        else:
            g._login_user = user
    else:
        g._login_user = login_manager.anonymous_user()


@app.after_request
def add_auth_no_cache_headers(response):
    """
    1. Prevent browser back-button cache (bfcache) on login and protected views.
    2. Convert form redirects for X-Tab-Auth-Form requests into JSON redirects so
       the browser navigates in a fresh clean window with per-tab Bearer auth.
    3. Auto-inject CSRF meta tag and tab-auth.js into HTML pages so every page
       automatically attaches Authorization: Bearer <token> from sessionStorage.
    """
    protected_prefixes = ('/login', '/logout', '/dashboard', '/admin', '/profile', '/coordinator', '/supervisor', '/student')
    if request.path.startswith(protected_prefixes):
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'

    # Strip any accidental Flask-Login remember_token cookie
    if request.cookies.get('remember_token') and request.path in ('/login', '/logout', '/authorize'):
        response.delete_cookie('remember_token')

    # Convert server redirects on intercepted per-tab form POSTs into JSON redirects
    if (
        request.headers.get('X-Tab-Auth-Form') == '1'
        and response.status_code in (301, 302, 303, 307, 308)
        and response.headers.get('Location')
    ):
        target_location = response.headers.get('Location')
        set_cookies = response.headers.getlist('Set-Cookie')
        json_resp = make_response(jsonify({'tab_redirect': target_location}), 200)
        for cookie_val in set_cookies:
            json_resp.headers.add('Set-Cookie', cookie_val)
        json_resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        return json_resp

    # Auto-inject per-tab auth client and CSRF meta tag into rendered HTML pages
    content_type = (response.content_type or '').lower()
    if (
        'text/html' in content_type
        and not response.direct_passthrough
        and response.status_code < 500
    ):
        try:
            body = response.get_data(as_text=True)
            if 'data-tab-auth-loader="1"' not in body and 'tab-auth.js' not in body:
                csrf_val = generate_csrf()
                inject_parts = []
                if 'name="csrf-token"' not in body:
                    inject_parts.append(f'<meta name="csrf-token" content="{csrf_val}">')
                inject_parts.append('<script src="/static/js/tab-auth.js"></script>')
                snippet = '\n    '.join(inject_parts) + '\n'
                lower_body = body.lower()
                head_idx = lower_body.find('</head>')
                if head_idx != -1:
                    body = body[:head_idx] + snippet + body[head_idx:]
                else:
                    body_idx = lower_body.rfind('</body>')
                    if body_idx != -1:
                        body = body[:body_idx] + snippet + body[body_idx:]
                    else:
                        body = body + snippet
                response.set_data(body)
        except Exception as inject_err:
            logging.debug(f"Skipped tab-auth injection for {request.path}: {inject_err}")

    return response


@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    if _expects_json_response(request) or request.headers.get('X-Tab-Auth-Form') == '1' or request.headers.get('X-Tab-Auth-Load') == '1':
        return jsonify({
            'success': False,
            'error': 'Your security token expired. Please refresh this tab and try again.',
            'code': 400,
        }), 400
    flash('Your session expired. Please try again.', 'warning')
    if request.path == '/login':
        return redirect(url_for('login'))
    fallback = url_for('dashboard') if current_user.is_authenticated else url_for('login')
    return redirect(request.referrer or fallback)

@app.errorhandler(404)
def page_not_found(e):
    if _expects_json_response(request):
        return jsonify({'success': False, 'error': 'Resource not found', 'code': 404}), 404
    return render_template('404.html'), 404

@app.errorhandler(500)
def internal_server_error(e):
    logging.error(f"500 error: {e}")
    if _expects_json_response(request):
        return jsonify({'success': False, 'error': 'Internal server error', 'code': 500}), 500
    return render_template('500.html'), 500

# ==================== WebSocket (SocketIO) Event Handlers ====================

def _get_socket_user(auth=None):
    """Resolve authenticated user for SocketIO strictly from per-tab Bearer token."""
    sid = getattr(request, 'sid', None)
    if auth and isinstance(auth, dict) and auth.get('token'):
        user = verify_tab_session_token(auth.get('token'), attach_to_g=False)
        if user and sid:
            _socket_tab_sessions[sid] = {
                'user_id': user.id,
                'role': user.role,
                'department': user.department,
                'token': auth.get('token'),
            }
            return user

    token = extract_bearer_token(request)
    if token:
        user = verify_tab_session_token(token, attach_to_g=False)
        if user and sid:
            _socket_tab_sessions[sid] = {
                'user_id': user.id,
                'role': user.role,
                'department': user.department,
                'token': token,
            }
            return user

    if sid and sid in _socket_tab_sessions:
        saved = _socket_tab_sessions[sid]
        user = verify_tab_session_token(saved.get('token'), attach_to_g=False)
        if user:
            return user
        _socket_tab_sessions.pop(sid, None)
    return None


@socketio.on('connect')
def handle_connect(auth=None):
    """Handle client connection to WebSocket using per-tab Bearer token."""
    user = _get_socket_user(auth)
    if user:
        user_room = f"user_{user.id}"
        join_room(user_room)
        emit('connect_response', {'data': 'Connected to real-time updates'})
        logging.info(f"User {user.id} connected to WebSocket")


@socketio.on('disconnect')
def handle_disconnect():
    """Handle client disconnection."""
    sid = getattr(request, 'sid', None)
    info = _socket_tab_sessions.pop(sid, None) if sid else None
    if info:
        logging.info(f"User {info['user_id']} disconnected from WebSocket")


@socketio.on('join_dashboard')
def on_join_dashboard(data):
    """User joins their dashboard room."""
    user = _get_socket_user()
    if user:
        role = user.role
        user_id = user.id
        room = f"{role}_{user_id}"
        join_room(room)
        emit('status', {'msg': f'User joined {role} dashboard'})

def _compute_role_dashboard_counts(user_id, role, department=None):
    """Compute consistent live dashboard counters for both SocketIO and HTTP polling."""
    if role == 'admin':
        return {
            'users_count': User.query.filter(User.role != 'admin').count(),
            'projects_count': StudentGroup.query.count(),
            'groups_count': StudentGroup.query.count(),
            'recent_activity': 'Updated activity feed'
        }
    if role in ['cordinator', 'teacher']:
        dept_group_ids = []
        if department:
            dept_lower = department.strip().lower()
            dept_student_ids = [
                u.id for u in User.query.filter_by(role='student').all()
                if u.department and u.department.strip().lower() == dept_lower
            ]
            if dept_student_ids:
                dept_group_ids = [
                    gid for (gid,) in db.session.query(GroupMember.group_id)
                    .filter(GroupMember.user_id.in_(dept_student_ids)).distinct().all()
                ]
        else:
            dept_group_ids = [g.id for g in StudentGroup.query.all()]
        return {
            'groups_count': len(dept_group_ids),
            'pending_tasks': 'Updated pending tasks'
        }
    if role == 'supervisor':
        all_sup_groups = StudentGroup.query.filter_by(supervisor_id=user_id).all()
        approved_group_ids = []
        for g in all_sup_groups:
            lp = ProjectProposal.query.filter_by(group_id=g.id).order_by(ProjectProposal.created_at.desc()).first()
            if lp and lp.status == 'Approved':
                approved_group_ids.append(g.id)
        all_remarks = Remark.query.filter(Remark.group_id.in_(approved_group_ids)).count() if approved_group_ids else 0
        return {
            'groups_count': len(approved_group_ids),
            'remarks_count': all_remarks,
            'pending_submissions': 'Updated submissions'
        }
    if role == 'student':
        student_group_membership = GroupMember.query.filter_by(user_id=user_id).first()
        if student_group_membership:
            student_group = StudentGroup.query.get(student_group_membership.group_id)
            assigned_works = AssignedWork.query.filter(
                AssignedWork.group_id == student_group.id,
                db.or_(AssignedWork.assigned_to == user_id, AssignedWork.assigned_to == None)
            ).all() if student_group else []
            return {
                'assigned_work_total': len(assigned_works),
                'assigned_work_pending': sum(1 for w in assigned_works if w.status in ('Pending', 'In Progress')),
                'assigned_work_completed': sum(1 for w in assigned_works if w.status == 'Completed'),
                'assigned_work_overdue': sum(1 for w in assigned_works if w.status == 'Overdue')
            }
        return {'assigned_work_total': 0, 'assigned_work_pending': 0}
    return {}


@socketio.on('request_dashboard_update')
def handle_dashboard_update(data):
    """Send updated dashboard data to requesting user"""
    user = _get_socket_user()
    if not user:
        return
    try:
        updated_data = _compute_role_dashboard_counts(
            user.id, user.role, user.department
        )
        emit('dashboard_update', updated_data)
    except Exception as e:
        logging.error(f"Error fetching dashboard update: {e}")
        emit('error', {'msg': 'Failed to fetch update'})

@app.route('/dashboard/update_data')
@login_required
def dashboard_update_data():
    """HTTP fallback endpoint for dashboard data polling"""
    try:
        updated_data = _compute_role_dashboard_counts(
            current_user.id, current_user.role, current_user.department
        )
        return jsonify(updated_data)
    except Exception as e:
        logging.error(f"Error fetching dashboard update data: {e}")
        return jsonify({'error': 'Failed to fetch update'}), 500

@socketio.on('notify_task_update')
def handle_task_update(data):
    """Broadcast task/assignment update to relevant users"""
    if not _get_socket_user():
        return
    
    # Broadcast to group members
    if 'group_id' in data:
        group = StudentGroup.query.get(data['group_id'])
        if group:
            group_members = GroupMember.query.filter_by(group_id=group.id).all()
            for member in group_members:
                socketio.emit('task_updated', data, room=f"user_{member.user_id}")
            # Also notify supervisor
            if group.supervisor_id:
                socketio.emit('task_updated', data, room=f"user_{group.supervisor_id}")

@socketio.on('notify_notification')
def handle_new_notification(data):
    """Broadcast new notification to recipient"""
    if not _get_socket_user():
        return
    
    if 'user_id' in data:
        socketio.emit('new_notification', data, room=f"user_{data['user_id']}")

@socketio.on('notify_submission')
def handle_submission_update(data):
    """Broadcast submission update to supervisors/teachers"""
    if not _get_socket_user():
        return
    
    if 'group_id' in data:
        group = StudentGroup.query.get(data['group_id'])
        if group and group.supervisor_id:
            socketio.emit('submission_updated', data, room=f"user_{group.supervisor_id}")

@socketio.on('notify_remark')
def handle_remark_update(data):
    """Broadcast new remark to students"""
    if not _get_socket_user():
        return
    
    if 'group_id' in data:
        group = StudentGroup.query.get(data['group_id'])
        if group:
            group_members = GroupMember.query.filter_by(group_id=group.id).all()
            for member in group_members:
                socketio.emit('remark_received', data, room=f"user_{member.user_id}")

@app.route('/health')
def health_check():
    return jsonify({'status': 'ok'}), 200

@login_manager.user_loader
def load_user(user_id):
    # Intentionally disabled so shared Flask session / remember cookies can
    # NEVER authenticate or overwrite a tab's identity. Per-tab authentication
    # is resolved strictly via Authorization: Bearer <token> in request_loader.
    return None


@login_manager.request_loader
def load_user_from_request(req):
    """Resolve authenticated user strictly from Authorization: Bearer <token>."""
    if getattr(g, '_tab_auth_checked', False):
        return getattr(g, 'current_tab_user', None)
    token = extract_bearer_token(req)
    if not token:
        return None
    return verify_tab_session_token(token, attach_to_g=True)


@login_manager.unauthorized_handler
def handle_unauthorized():
    """
    For native browser top-level GET navigations without an Authorization header,
    serve the lightweight tab_auth_loader shell so the tab can attach its own
    sessionStorage Bearer token (preserving per-tab sessions across refreshes).
    For all API/fetch/JSON/invalid-token requests, return 401 JSON.
    """
    accept = (request.headers.get('Accept') or '').lower()
    has_auth_header = bool(request.headers.get('Authorization'))
    is_tab_loader_fetch = (
        request.headers.get('X-Tab-Auth-Load') == '1'
        or request.headers.get('X-Tab-Auth-Form') == '1'
    )
    is_browser_html_nav = (
        request.method == 'GET'
        and 'text/html' in accept
        and not has_auth_header
        and not is_tab_loader_fetch
        and not _expects_json_response(request)
    )
    if is_browser_html_nav:
        resp = make_response(render_template('tab_auth_loader.html'), 200)
        resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        resp.headers['Pragma'] = 'no-cache'
        resp.headers['Expires'] = '0'
        return resp

    return jsonify({
        'success': False,
        'error': 'Authentication required',
        'code': 401,
    }), 401


@app.route('/api/auth/me', methods=['GET'])
def api_auth_me():
    """Verify the current tab's Authorization: Bearer <token> session."""
    if not current_user.is_authenticated or not getattr(g, 'tab_session', None):
        return jsonify({'authenticated': False, 'error': 'Invalid or missing bearer token'}), 401
    tab_session = g.tab_session
    return jsonify({
        'authenticated': True,
        'user': _serialize_auth_user(current_user),
        'expires_at': tab_session.expires_at.isoformat() + 'Z',
    }), 200


@app.route('/')
def index():
    return render_template('index.html')

def _get_configured_admin_email():
    return (os.environ.get('ADMIN_EMAIL') or 'admin@example.com').strip().lower()

@app.route('/login', methods=['GET', 'POST'])
@rate_limit('10 per minute', methods=['POST'])
def login():
    if request.method == 'POST':
        wants_json = _expects_json_response(request) or request.is_json
        payload = request.get_json(silent=True) if request.is_json else None

        if payload is not None:
            email = (payload.get('email') or '').strip().lower()
            password = payload.get('password') or ''
            selected_role = (payload.get('role') or '').strip().lower()
            raw_remember = payload.get('rememberMe', payload.get('remember', False))
            remember = str(raw_remember).lower() in ('1', 'true', 'on', 'yes')
            next_page = payload.get('next') or request.args.get('next')
        else:
            email = (request.form.get('email') or '').strip().lower()
            password = request.form.get('password') or ''
            selected_role = (request.form.get('role') or '').strip().lower()
            remember = (request.form.get('rememberMe') == 'on') or (request.form.get('remember') == 'on')
            next_page = request.form.get('next') or request.args.get('next')

        # Get client IP and user agent for logging
        client_ip = request.remote_addr
        user_agent = request.headers.get('User-Agent', 'Unknown')[:255]

        def _login_error(msg, status=401):
            if wants_json:
                return jsonify({'success': False, 'error': msg}), status
            flash(msg, 'danger')
            return render_template('login_simple.html'), status

        if not email or not password or not selected_role:
            return _login_error('Please enter your email, password, and role.', status=400)

        user = User.query.filter(db.func.lower(User.email) == email).first()

        if user and user.check_password(password):
            # Check if the selected role matches the user's role in the database
            # Treat 'teacher' and 'cordinator' as interchangeable roles
            user_role_normalized = 'cordinator' if user.role == 'teacher' else user.role
            selected_role_normalized = 'cordinator' if selected_role == 'teacher' else selected_role

            if user_role_normalized != selected_role_normalized:
                # Log failed attempt due to role mismatch
                login_attempt = LoginAttempt(
                    email=email,
                    success=False,
                    ip_address=client_ip,
                    user_agent=user_agent,
                    user_id=user.id
                )
                db.session.add(login_attempt)
                db.session.commit()

                return _login_error(f'Invalid role selected. You are registered as a {user.role}.', status=401)

            # Strict admin credential lock: only the configured admin account
            # (default: admin@example.com) may sign in as administrator.
            if user_role_normalized == 'admin' and email != _get_configured_admin_email():
                login_attempt = LoginAttempt(
                    email=email,
                    success=False,
                    ip_address=client_ip,
                    user_agent=user_agent,
                    user_id=user.id
                )
                db.session.add(login_attempt)
                db.session.commit()
                return _login_error('Invalid email or password', status=401)

            # Log successful login
            login_attempt = LoginAttempt(
                email=email,
                success=True,
                ip_address=client_ip,
                user_agent=user_agent,
                user_id=user.id
            )
            db.session.add(login_attempt)
            db.session.commit()

            # Issue an isolated per-tab Bearer JWT (do NOT call login_user / Set-Cookie)
            token, tab_session = create_tab_session_token(
                user,
                remember=remember,
                ip_address=client_ip,
                user_agent=user_agent,
            )

            if next_page:
                parsed_next = urlparse(next_page)
                if parsed_next.netloc != '' or parsed_next.scheme != '' or not next_page.startswith('/'):
                    next_page = None
                elif next_page.startswith('/login') or next_page.startswith('/logout'):
                    next_page = None

            target_redirect = next_page or _get_role_dashboard_url(user)

            # Return JSON token response so the browser stores it in THIS tab's sessionStorage
            resp = make_response(jsonify({
                'success': True,
                'token': token,
                'token_type': 'Bearer',
                'expires_at': tab_session.expires_at.isoformat() + 'Z',
                'user': _serialize_auth_user(user),
                'redirect': target_redirect,
            }), 200)
            resp.delete_cookie('remember_token')
            return resp
        else:
            # Log failed login attempt
            login_attempt = LoginAttempt(
                email=email,
                success=False,
                ip_address=client_ip,
                user_agent=user_agent,
                user_id=user.id if user else None
            )
            db.session.add(login_attempt)
            db.session.commit()

            return _login_error('Invalid email or password', status=401)

    # Always render login page so users can open a new tab and sign into another account
    return render_template('login_simple.html')

@app.route('/login/modern')
def login_modern():
    return redirect(url_for('login'))

@app.route('/signup', methods=['GET', 'POST'])
@rate_limit('5 per minute')
def signup():
    flash('Accounts are created by your Administrator. Please sign in with your institutional credentials.', 'info')
    return redirect(url_for('login'))

@app.route('/logout', methods=['GET', 'POST'])
def logout():
    """
    Revoke ONLY the requesting tab's Bearer session token without clearing shared
    CSRF cookies or affecting any other open tab's session.
    """
    token = extract_bearer_token(request)
    if token:
        revoke_tab_session(token)

    for legacy_key in _LEGACY_AUTH_SESSION_KEYS:
        session.pop(legacy_key, None)

    if request.method == 'POST' or _expects_json_response(request):
        resp = make_response(jsonify({
            'success': True,
            'message': 'Logged out of this tab.',
            'redirect': url_for('login'),
        }), 200)
        resp.delete_cookie('remember_token')
        return resp

    resp = make_response(render_template('tab_logout_cleanup.html', redirect_url=url_for('index')), 200)
    resp.delete_cookie('remember_token')
    return resp

@app.route('/profile')
@login_required
def profile():
    """Display user profile page with extended metadata."""
    if current_user.role == 'admin':
        return redirect(url_for('admin_profile'))
    student_group = None
    supervisor_user = None
    if current_user.role == 'student':
        membership = GroupMember.query.filter_by(user_id=current_user.id).first()
        if membership:
            student_group = StudentGroup.query.get(membership.group_id)
            if student_group and student_group.supervisor_id:
                supervisor_user = User.query.get(student_group.supervisor_id)
    return render_template('profile.html', user=current_user, student_group=student_group, supervisor_user=supervisor_user)

@app.route('/profile/change_password', methods=['POST'])
@login_required
def profile_change_password():
    """Allow any authenticated user to change their own password."""
    current_password = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')

    if not current_user.check_password(current_password):
        flash('Current password is incorrect.', 'danger')
        return redirect(url_for('profile'))
    if len(new_password) < 8:
        flash('New password must be at least 8 characters long.', 'danger')
        return redirect(url_for('profile'))
    if new_password != confirm_password:
        flash('New passwords do not match.', 'danger')
        return redirect(url_for('profile'))
    if new_password == current_password:
        flash('New password must be different from your current password.', 'danger')
        return redirect(url_for('profile'))

    try:
        current_user.set_password(new_password)
        db.session.commit()
        flash('Your password has been updated successfully.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error updating password: {str(e)}', 'danger')
    return redirect(url_for('profile'))

@app.route('/notifications/mark_read', methods=['POST'])
@login_required
def mark_notifications_read():
    """Mark all unread notifications for the current user as read."""
    try:
        Notification.query.filter_by(user_id=current_user.id, is_read=False).update({'is_read': True})
        db.session.commit()
    except Exception:
        db.session.rollback()
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': True})
    return redirect(request.referrer or url_for('dashboard'))

@app.route('/dashboard')
@login_required
def dashboard():
    """Generic dashboard route that redirects based on user role"""
    if current_user.role == 'admin':
        return redirect(url_for('dashboard_admin'))
    elif current_user.role in ('cordinator', 'teacher'):
        return redirect(url_for('dashboard_cordinator'))
    elif current_user.role == 'supervisor':
        return redirect(url_for('dashboard_supervisor'))
    elif current_user.role == 'student':
        return redirect(url_for('dashboard_student'))
    else:
        return redirect(url_for('index'))

# Role-based access decorator
def role_required(role):
    def decorator(f):
        @wraps(f)
        @login_required
        def decorated_function(*args, **kwargs):
            if current_user.role != role:
                flash('You do not have access to this dashboard.', 'danger')
                return redirect(url_for('index'))
            return f(*args, **kwargs)
        return decorated_function
    return decorator

@app.route('/delete_user/<int:user_id>')
@login_required
def delete_user(user_id):
    if current_user.role != 'admin':
        flash('You do not have permission to delete users.', 'danger')
        return redirect(url_for('dashboard'))
    
    user = User.query.get_or_404(user_id)
    
    db.session.delete(user)
    db.session.commit()
    
    flash(f'User {user.email} has been deleted.', 'success')
    return redirect(url_for('dashboard'))

@app.route('/dashboard_cordinator')
@login_required
def dashboard_cordinator():
    # Allow cordinator and teacher roles (teacher is legacy name for cordinator)
    allowed_roles = {"cordinator", "teacher"}
    if current_user.role not in allowed_roles:
        flash("Access denied.")
        return redirect(url_for('dashboard'))
    
    # Get all groups created/managed by the current coordinator
    created_groups = StudentGroup.query.filter_by(supervisor_id=current_user.id).order_by(StudentGroup.group_id.asc()).all()
    active_groups = [group for group in created_groups if group.project_title != 'Pending Project Details']
    pending_groups = [group for group in created_groups if group.project_title == 'Pending Project Details']
    
    # Get all students in the coordinator-created groups
    supervised_student_ids = []
    for group in created_groups:
        group_members = GroupMember.query.filter_by(group_id=group.id).all()
        supervised_student_ids.extend([member.user_id for member in group_members])
    
    # Fetch the actual student objects
    supervised_students = User.query.filter(User.id.in_(supervised_student_ids)).all() if supervised_student_ids else []

    # Restrict coordinators to see only students from their own department
    coordinator_department = current_user.department.strip() if current_user.department else 'Unknown'
    department_students = []
    department_groups = []
    department_group_students = []
    department_unassigned_students = []
    department_project_titles = set()
    department_group_map = {}
    department_student_group_map = {}
    students = []

    if current_user.role in allowed_roles and current_user.department:
        dept_lower = current_user.department.strip().lower()
        supervised_students = [student for student in supervised_students if student.department and student.department.strip().lower() == dept_lower]

        department_students = [u for u in User.query.filter_by(role='student').all() if u.department and u.department.strip().lower() == dept_lower]
        department_student_ids = [student.id for student in department_students]
        department_group_students = []

        if department_student_ids:
            department_group_ids = [group_id for (group_id,) in db.session.query(GroupMember.group_id).filter(GroupMember.user_id.in_(department_student_ids)).distinct().all()]
            if department_group_ids:
                department_groups = StudentGroup.query.filter(StudentGroup.id.in_(department_group_ids)).all()
                department_group_map = {group.id: group for group in department_groups}

                group_members = GroupMember.query.filter(GroupMember.group_id.in_(department_group_ids)).all()
                department_group_member_ids = [member.user_id for member in group_members]
                department_student_group_map = {member.user_id: member.group_id for member in group_members}
                department_group_students = User.query.filter(User.id.in_(department_group_member_ids)).all() if department_group_member_ids else []
            else:
                department_group_students = []
                department_group_map = {}
                department_student_group_map = {}

            department_assigned_student_ids = [user_id for (user_id,) in db.session.query(GroupMember.user_id).filter(GroupMember.user_id.in_(department_student_ids)).distinct().all()]
            department_unassigned_students = [student for student in department_students if student.id not in department_assigned_student_ids]
            department_project_titles = {group.project_title for group in department_groups if group.project_title}
        else:
            department_group_students = []
            department_group_map = {}
            department_student_group_map = {}

    # Build a normalized student list with group information for display and filtering
    students = []
    for student in department_students:
        group_id = department_student_group_map.get(student.id)
        group = department_group_map.get(group_id) if group_id else None
        students.append({
            'id': student.id,
            'first_name': student.first_name,
            'last_name': student.last_name,
            'email': student.email,
            'program': student.program or 'N/A',
            'semester': student.semester or 'N/A',
            'group_label': group.group_id if group else 'Ungrouped',
            'group_project': group.project_title if group and group.project_title else 'N/A',
            'grouped': bool(group)
        })

    department_student_count = len(department_students)
    department_group_count = len(department_groups)
    department_project_count = len(department_project_titles) if department_project_titles else department_group_count
    department_unassigned_count = len(department_unassigned_students)

    # Get all remarks for the coordinator's department groups
    all_remarks = []
    for group in department_groups:
        remarks = Remark.query.filter_by(group_id=group.id).order_by(Remark.timestamp.desc()).all()
        for remark in remarks:
            all_remarks.append({
                'content': remark.content,
                'teacher_name': f"{remark.teacher.first_name} {remark.teacher.last_name}",
                'timestamp': remark.timestamp,
                'group_id': group.group_id,
                'project_title': group.project_title
            })
    
    # Build coordinator schedule summaries
    today = datetime.datetime.now().strftime('%A')
    tomorrow = (datetime.datetime.now() + datetime.timedelta(days=1)).strftime('%A')

    # Get assigned works for all department groups
    supervised_group_ids = [g.id for g in department_groups]
    all_assigned_works = AssignedWork.query.filter(
        AssignedWork.group_id.in_(supervised_group_ids)
    ).order_by(
        db.case((AssignedWork.due_date == None, 1), else_=0),
        AssignedWork.due_date.asc()
    ).all() if supervised_group_ids else []
    
    # Get vivas for department groups
    all_vivas = Viva.query.filter(
        Viva.group_id.in_(supervised_group_ids)
    ).order_by(Viva.scheduled_date.asc()).all() if supervised_group_ids else []

    # Build coordinator schedule summaries
    today_date = datetime.datetime.now().date()
    tomorrow_date = today_date + datetime.timedelta(days=1)
    today_schedules = [work for work in all_assigned_works if work.due_date == today_date]
    tomorrow_schedules = [work for work in all_assigned_works if work.due_date == tomorrow_date]
    upcoming_deadlines = [work for work in all_assigned_works if work.due_date and work.due_date > tomorrow_date]
    overdue_tasks_count = sum(1 for work in all_assigned_works if work.is_overdue)
    today_vivas = [v for v in all_vivas if v.scheduled_date == today_date]
    tomorrow_vivas = [v for v in all_vivas if v.scheduled_date == tomorrow_date]
    upcoming_vivas = [v for v in all_vivas if v.scheduled_date and v.scheduled_date > tomorrow_date]

    # Get project statuses for department groups
    all_project_statuses = {ps.group_id: ps for ps in ProjectStatus.query.filter(
        ProjectStatus.group_id.in_(supervised_group_ids)
    ).all()} if supervised_group_ids else {}

    # Get project details (progress) for department groups
    all_project_details = {pd.group_id: pd for pd in ProjectDetails.query.filter(
        ProjectDetails.group_id.in_(supervised_group_ids)
    ).all()} if supervised_group_ids else {}
    
    # Calculate overall project progress from real data
    if all_project_details:
        total_progress = sum(pd.progress for pd in all_project_details.values() if pd.progress)
        project_progress = total_progress // len(all_project_details) if all_project_details else 0
    elif all_assigned_works:
        completed = sum(1 for w in all_assigned_works if w.status == 'Completed')
        project_progress = int((completed / len(all_assigned_works)) * 100) if all_assigned_works else 0
    else:
        project_progress = 0
    
    # Get groups assigned to this cordinator for evaluation (via ProjectStatus)
    assigned_project_statuses = ProjectStatus.query.filter_by(teacher_id=current_user.id).all()
    assigned_group_ids = [ps.group_id for ps in assigned_project_statuses]
    assigned_groups = StudentGroup.query.filter(StudentGroup.id.in_(assigned_group_ids)).all() if assigned_group_ids else []
    
    # Get count of assigned groups
    assigned_groups_count = len(assigned_groups)
    pending_evaluations_count = ProjectStatus.query.filter_by(teacher_id=current_user.id, status='Pending').count()
    
    # Get submissions for supervised groups
    all_submissions = Submission.query.filter(Submission.group_id.in_(supervised_group_ids)).order_by(Submission.created_at.desc()).all() if supervised_group_ids else []

    # Compute pending groups (groups with no submissions) and overdue works
    submission_group_ids = {s.group_id for s in all_submissions} if all_submissions else set()
    submitted_groups_count = len(submission_group_ids)
    pending_groups_calc = [g for g in department_groups if g.id not in submission_group_ids] if department_groups else []
    late_submissions_calc = [w for w in all_assigned_works if w.is_overdue]

    # Department supervisors, evaluators, rooms & resources for Coordinator actions
    dept_lower_check = current_user.department.strip().lower() if current_user.department else None
    all_supervisors_list = User.query.filter(User.role == 'supervisor').order_by(User.first_name.asc()).all()
    if dept_lower_check:
        department_supervisors = [
            s for s in all_supervisors_list
            if s.department and s.department.strip().lower() == dept_lower_check
        ] or all_supervisors_list
    else:
        department_supervisors = all_supervisors_list

    department_evaluators = User.query.filter(User.role.in_(['supervisor', 'cordinator', 'teacher'])).order_by(User.first_name.asc()).all()
    if dept_lower_check:
        dept_evals = [e for e in department_evaluators if e.department and e.department.strip().lower() == dept_lower_check]
        if dept_evals:
            department_evaluators = dept_evals

    all_rooms = Room.query.order_by(Room.name.asc()).all()
    coordinator_resources = Resource.query.order_by(Resource.created_at.desc()).all()

    # Get project proposals for this coordinator (including department proposals where coordinator_id was None)
    dept_proposals_all = ProjectProposal.query.filter(
        db.or_(
            ProjectProposal.coordinator_id == current_user.id,
            db.and_(
                ProjectProposal.coordinator_id == None,
                ProjectProposal.group_id.in_(supervised_group_ids) if supervised_group_ids else False
            )
        )
    ).order_by(ProjectProposal.created_at.desc()).all()
    pending_proposals = [p for p in dept_proposals_all if p.status == 'Pending']
    approved_proposals = [p for p in dept_proposals_all if p.status == 'Approved']
    rejected_proposals = [p for p in dept_proposals_all if p.status == 'Rejected']

    # Build interactive Chart.js datasets for Coordinator dashboard
    status_counts = {'Pending': 0, 'Accepted': 0, 'Conditionally Accepted': 0, 'Deferred': 0, 'Completed': 0}
    progress_buckets = [0, 0, 0, 0]
    for g in department_groups:
        ps = all_project_statuses.get(g.id)
        st = ps.status if ps and ps.status in status_counts else 'Pending'
        status_counts[st] += 1
        pd = all_project_details.get(g.id)
        prog = pd.progress if pd and pd.progress is not None else 0
        if prog <= 25:
            progress_buckets[0] += 1
        elif prog <= 50:
            progress_buckets[1] += 1
        elif prog <= 75:
            progress_buckets[2] += 1
        else:
            progress_buckets[3] += 1

    sup_workload_labels = []
    sup_workload_counts = []
    for sup in department_supervisors[:8]:
        sup_workload_labels.append(f"{sup.first_name} {sup.last_name}".strip())
        sup_workload_counts.append(sum(1 for g in department_groups if g.supervisor_id == sup.id))

    coordinator_chart_data = {
        'group_statuses': {
            'labels': ['Pending', 'Accepted', 'Conditional', 'Deferred', 'Completed'],
            'values': [status_counts['Pending'], status_counts['Accepted'], status_counts['Conditionally Accepted'], status_counts['Deferred'], status_counts['Completed']],
        },
        'supervisor_workload': {
            'labels': sup_workload_labels,
            'values': sup_workload_counts,
        },
        'progress_buckets': {
            'labels': ['0–25%', '26–50%', '51–75%', '76–100%'],
            'values': progress_buckets,
        },
        'proposals': {
            'labels': ['Pending', 'Approved', 'Rejected'],
            'values': [len(pending_proposals), len(approved_proposals), len(rejected_proposals)],
        },
        'students_split': {
            'labels': ['Grouped', 'Ungrouped'],
            'values': [max(department_student_count - department_unassigned_count, 0), department_unassigned_count],
        }
    }

    return render_template('dashboard_cordinator.html', 
                          current_user=current_user,
                          coordinator_department=coordinator_department,
                          department_student_count=department_student_count,
                          department_group_count=department_group_count,
                          department_project_count=department_project_count,
                          department_unassigned_count=department_unassigned_count,
                          department_groups=department_groups,
                          department_unassigned_students=department_unassigned_students,
                          department_supervisors=department_supervisors,
                          department_evaluators=department_evaluators,
                          all_rooms=all_rooms,
                          resources=coordinator_resources,
                          today_date_str=today_date.strftime('%Y-%m-%d'),
                          submitted_groups_count=submitted_groups_count,
                          coordinator_chart_data=coordinator_chart_data,
                          groups=department_groups,
                          created_groups=created_groups,
                          active_groups=active_groups,
                          assigned_groups=assigned_groups,
                          students=students,
                          remarks=all_remarks,
                          today=today,
                          assigned_groups_count=assigned_groups_count,
                          pending_evaluations_count=pending_evaluations_count,
                          all_assigned_works=all_assigned_works,
                          all_vivas=all_vivas,
                          today_schedules=today_schedules,
                          tomorrow_schedules=tomorrow_schedules,
                          upcoming_deadlines=upcoming_deadlines,
                          overdue_tasks_count=overdue_tasks_count,
                          today_vivas=today_vivas,
                          tomorrow_vivas=tomorrow_vivas,
                          upcoming_vivas=upcoming_vivas,
                          all_project_statuses=all_project_statuses,
                          all_project_details=all_project_details,
                          project_progress=project_progress,
                          all_submissions=all_submissions,
                          supervised_groups=department_groups,
                          pending_groups=pending_groups_calc,
                          late_submissions=late_submissions_calc,
                          pending_proposals=pending_proposals,
                          approved_proposals=approved_proposals,
                          rejected_proposals=rejected_proposals)

def _coordinator_owns_group(group, coordinator_user):
    """Return True if a group belongs to the coordinator's department (or coordinator has no department set)."""
    if not group:
        return False
    if coordinator_user.role == 'admin':
        return True
    if not coordinator_user.department:
        return True
    dept_lower = coordinator_user.department.strip().lower()
    if group.supervisor and group.supervisor.department and group.supervisor.department.strip().lower() == dept_lower:
        return True
    for m in group.members:
        if m.user and m.user.department and m.user.department.strip().lower() == dept_lower:
            return True
    return False

@app.route('/coordinator/schedule_viva', methods=['POST'])
@login_required
def coordinator_schedule_viva():
    """Coordinator schedules a Viva examination for a department group using Admin-configured rooms."""
    if current_user.role not in ('cordinator', 'teacher'):
        flash('Only coordinators can schedule vivas.', 'danger')
        return redirect(url_for('dashboard'))

    group_id = request.form.get('group_id', type=int)
    teacher_id = request.form.get('teacher_id', type=int)
    scheduled_date_str = request.form.get('scheduled_date', '').strip()
    scheduled_time = request.form.get('scheduled_time', '').strip()
    duration_minutes = request.form.get('duration_minutes', 30, type=int)
    location = request.form.get('location', '').strip()
    notes = request.form.get('notes', '').strip()

    if not all([group_id, teacher_id, scheduled_date_str, scheduled_time, location]):
        flash('Group, evaluator, date, time, and room are required to schedule a viva.', 'danger')
        return redirect(url_for('dashboard_cordinator') + '#schedule')

    group = StudentGroup.query.get_or_404(group_id)
    if not _coordinator_owns_group(group, current_user):
        flash('Access denied. This group is outside your department.', 'danger')
        return redirect(url_for('dashboard_cordinator') + '#schedule')

    try:
        scheduled_date = datetime.datetime.strptime(scheduled_date_str, '%Y-%m-%d').date()
    except ValueError:
        flash('Invalid date format.', 'danger')
        return redirect(url_for('dashboard_cordinator') + '#schedule')

    try:
        viva = Viva(
            group_id=group.id,
            teacher_id=teacher_id,
            scheduled_date=scheduled_date,
            scheduled_time=scheduled_time,
            duration_minutes=max(15, min(180, duration_minutes or 30)),
            location=location,
            status='Scheduled',
            notes=notes or None
        )
        db.session.add(viva)
        # Ensure evaluator has a ProjectStatus tracking row if none exists
        existing_ps = ProjectStatus.query.filter_by(group_id=group.id, teacher_id=teacher_id).first()
        if not existing_ps:
            db.session.add(ProjectStatus(group_id=group.id, teacher_id=teacher_id, status='Pending'))
        # Notify all students in the group
        for member in group.members:
            db.session.add(Notification(
                user_id=member.user_id,
                message=f"Viva scheduled for {group.group_id} on {scheduled_date.strftime('%d %b %Y')} at {scheduled_time} in {location}.",
                notification_type='viva_scheduled',
                is_read=False
            ))
        db.session.commit()
        flash(f'Viva scheduled for {group.group_id} on {scheduled_date.strftime("%d %b %Y")} at {scheduled_time}.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error scheduling viva: {str(e)}', 'danger')
    return redirect(url_for('dashboard_cordinator') + '#schedule')

@app.route('/coordinator/delete_viva/<int:viva_id>', methods=['POST'])
@login_required
def coordinator_delete_viva(viva_id):
    """Coordinator cancels/deletes a scheduled Viva for a department group."""
    if current_user.role not in ('cordinator', 'teacher'):
        flash('Access denied.', 'danger')
        return redirect(url_for('dashboard'))

    viva = Viva.query.get_or_404(viva_id)
    if not _coordinator_owns_group(viva.group, current_user):
        flash('Access denied. This viva is outside your department.', 'danger')
        return redirect(url_for('dashboard_cordinator') + '#schedule')

    try:
        db.session.delete(viva)
        db.session.commit()
        flash('Viva schedule removed successfully.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error removing viva: {str(e)}', 'danger')
    return redirect(url_for('dashboard_cordinator') + '#schedule')

@app.route('/coordinator/evaluate_group', methods=['POST'])
@login_required
def coordinator_evaluate_group():
    """Coordinator updates official evaluation status & feedback for a department group."""
    if current_user.role not in ('cordinator', 'teacher'):
        flash('Access denied.', 'danger')
        return redirect(url_for('dashboard'))

    group_id = request.form.get('group_id', type=int)
    status = request.form.get('status', 'Pending').strip()
    feedback = request.form.get('feedback', '').strip()
    student_feedback = request.form.get('student_feedback', '').strip()

    group = StudentGroup.query.get_or_404(group_id)
    if not _coordinator_owns_group(group, current_user):
        flash('Access denied. Group is outside your department.', 'danger')
        return redirect(url_for('dashboard_cordinator') + '#evaluations')

    if status not in ('Pending', 'Accepted', 'Conditionally Accepted', 'Deferred', 'Completed'):
        flash('Invalid evaluation status.', 'danger')
        return redirect(url_for('dashboard_cordinator') + '#evaluations')

    try:
        ps = ProjectStatus.query.filter_by(group_id=group.id, teacher_id=current_user.id).first()
        if not ps:
            ps = ProjectStatus(
                group_id=group.id,
                teacher_id=current_user.id,
                status=status,
                feedback=feedback or None,
                student_feedback=student_feedback or None
            )
            db.session.add(ps)
        else:
            ps.status = status
            if feedback:
                ps.feedback = feedback
            if student_feedback:
                ps.student_feedback = student_feedback
        db.session.commit()
        flash(f'Evaluation updated for {group.group_id}: {status}.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error saving evaluation: {str(e)}', 'danger')
    return redirect(url_for('dashboard_cordinator') + '#evaluations')

@app.route('/coordinator/export_report', methods=['GET'])
@login_required
def coordinator_export_report():
    """Export department FYP status report as CSV."""
    if current_user.role not in ('cordinator', 'teacher'):
        flash('Access denied.', 'danger')
        return redirect(url_for('dashboard'))

    import csv, io
    dept_lower = current_user.department.strip().lower() if current_user.department else None
    groups = StudentGroup.query.order_by(StudentGroup.group_id.asc()).all()
    if dept_lower:
        groups = [g for g in groups if _coordinator_owns_group(g, current_user)]

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(['Group ID', 'Project Title', 'Supervisor', 'Members', 'Progress (%)', 'Status', 'Submissions', 'Next Viva'])
    for g in groups:
        sup = f"{g.supervisor.first_name} {g.supervisor.last_name}" if g.supervisor else 'Unassigned'
        members = ', '.join(f"{m.user.first_name} {m.user.last_name}" for m in g.members if m.user)
        prog = g.details.progress if g.details and g.details.progress is not None else 0
        latest_ps = sorted(g.statuses, key=lambda s: s.created_at or datetime.datetime.min, reverse=True)[0] if g.statuses else None
        status = latest_ps.status if latest_ps else 'Pending'
        subs_count = len(g.submissions) if hasattr(g, 'submissions') else 0
        vivas = sorted(g.vivas, key=lambda v: v.scheduled_date) if hasattr(g, 'vivas') and g.vivas else []
        viva_str = f"{vivas[-1].scheduled_date.strftime('%Y-%m-%d')} {vivas[-1].scheduled_time}" if vivas else 'Not Scheduled'
        writer.writerow([g.group_id, g.project_title, sup, members, prog, status, subs_count, viva_str])

    timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    return app.response_class(
        buf.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=department_fyp_report_{timestamp}.csv'}
    )

@app.route('/dashboard_admin')
@login_required
def dashboard_admin():
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    # Import datetime as dt to avoid shadowing issues
    import datetime as dt
    
    # Get query parameters
    page = request.args.get('page', 1, type=int)
    per_page = 20  # Display 20 users per page
    search_query = request.args.get('search', '')
    role_filter = request.args.get('role', '')
    project_search_query = request.args.get('project_search', '').strip()
    project_department_filter = request.args.get('department', 'all')
    project_status_filter = request.args.get('status', 'all')
    project_semester_filter = request.args.get('semester', 'all')
    group_department_filter = request.args.get('group_department', 'all')
    group_status_filter = request.args.get('group_status', 'all')
    group_semester_filter = request.args.get('group_semester', 'all')
    
# Start with base query excluding admin accounts
    query = User.query.filter(User.role != 'admin')

    # Apply search filter if provided
    if search_query:
        search_term = f"%{search_query}%"
        query = query.filter(
            db.or_(
                User.email.like(search_term),
                User.first_name.like(search_term),
                User.last_name.like(search_term)
            )
        )

    # Apply role filter if provided
    if role_filter and role_filter != 'all':
        query = query.filter(User.role == role_filter)
    
    # Paginate the results
    users_paginated = query.paginate(page=page, per_page=per_page, error_out=False)
    users = users_paginated.items
    
    # Get all users for counting
    all_users = User.query.all()
    
    # Count users by role (treating 'teacher' and 'cordinator' as the same)
    all_students = [u for u in all_users if u.role == 'student']
    teachers = [u for u in all_users if u.role in ('teacher', 'cordinator')]
    supervisors = [u for u in all_users if u.role == 'supervisor']
    admins = [u for u in all_users if u.role == 'admin']
    
    # Get only available students (not already assigned to any group)
    assigned_student_ids = db.session.query(GroupMember.user_id).all()
    assigned_ids = [student[0] for student in assigned_student_ids]
    students = [u for u in all_students if u.id not in assigned_ids]
    
    # Get all projects/groups
    projects = StudentGroup.query.all()

    project_departments = sorted(
        {u.department for u in all_users if u.department},
        key=lambda value: value.lower()
    )
    project_semesters = sorted(
        {u.semester for u in all_students if u.semester},
        key=lambda value: (int(value) if str(value).isdigit() else str(value))
    )
    
    # Calculate project status counts based on actual ProjectStatus records
    # Get the latest status for each group
    latest_statuses = {}
    all_project_statuses = ProjectStatus.query.order_by(ProjectStatus.created_at.desc()).all()
    
    for ps in all_project_statuses:
        if ps.group_id not in latest_statuses:
            latest_statuses[ps.group_id] = ps.status
    
    # Get all groups
    groups = StudentGroup.query.all()

    from datetime import datetime, timedelta

    def get_group_latest_status(group):
        latest_status = None
        if getattr(group, 'statuses', None):
            latest_status = sorted(group.statuses, key=lambda status: status.created_at or dt.datetime.min, reverse=True)[0]
        return latest_status

    def get_group_semesters(group):
        semesters = []
        for member in getattr(group, 'members', []) or []:
            member_semester = getattr(member.user, 'semester', None)
            if member_semester:
                semesters.append(str(member_semester).strip())
        return semesters

    project_groups = []
    for group in groups:
        latest_status = get_group_latest_status(group)
        group_department = group.supervisor.department.strip() if group.supervisor and group.supervisor.department else ''
        group_status = latest_status.status if latest_status else 'Pending'
        group_semesters = get_group_semesters(group)
        search_text = ' '.join([
            str(group.group_id or ''),
            str(group.project_title or ''),
            str(group_department),
            str(group_status),
            ' '.join(group_semesters),
            str(group.supervisor.first_name if group.supervisor else ''),
            str(group.supervisor.last_name if group.supervisor else '')
        ]).lower()

        if project_search_query and project_search_query.lower() not in search_text:
            continue
        if project_department_filter != 'all' and group_department != project_department_filter:
            continue
        if project_status_filter != 'all' and group_status != project_status_filter:
            continue
        if project_semester_filter != 'all' and project_semester_filter not in group_semesters:
            continue

        project_groups.append(group)

    group_departments = sorted(
        {
            group.supervisor.department.strip()
            for group in groups
            if group.supervisor and group.supervisor.department
        },
        key=lambda value: value.lower()
    )
    group_semesters = sorted(
        {
            semester
            for group in groups
            for semester in get_group_semesters(group)
            if semester
        },
        key=lambda value: (int(value) if str(value).isdigit() else str(value))
    )

    filtered_groups = []
    for group in groups:
        latest_status = get_group_latest_status(group)
        group_department = group.supervisor.department.strip() if group.supervisor and group.supervisor.department else ''
        group_status = latest_status.status if latest_status else 'Pending'
        group_semesters = get_group_semesters(group)

        if group_department_filter != 'all' and group_department != group_department_filter:
            continue
        if group_status_filter != 'all' and group_status != group_status_filter:
            continue
        if group_semester_filter != 'all' and group_semester_filter not in group_semesters:
            continue

        filtered_groups.append(group)
    
    # Count groups with no status record as 'Pending'
    groups_without_status = len([g for g in groups if g.id not in latest_statuses])
    
    pending_count = list(latest_statuses.values()).count('Pending') + groups_without_status
    accepted_count = list(latest_statuses.values()).count('Accepted')
    conditional_count = list(latest_statuses.values()).count('Conditionally Accepted')
    deferred_count = list(latest_statuses.values()).count('Deferred')
    completed = list(latest_statuses.values()).count('Completed')

    total_projects = len(projects)
    ongoing_projects = pending_count + accepted_count + conditional_count
    completed_projects = completed
    rejected_projects = deferred_count

    total_groups_count = len(groups)
    completed_groups_count = completed
    active_groups_count = max(total_groups_count - completed_groups_count, 0)
    groups_without_supervisor_count = len([group for group in groups if not group.supervisor_id])
    
    # Keep old variable names for stat cards compatibility
    on_track = accepted_count
    at_risk = conditional_count
    delayed = deferred_count
    
    # Get all remarks
    remarks = Remark.query.all()
    
    # Calculate system usage analytics
    from datetime import datetime, timedelta
    now = dt.datetime.now()

    # Last 7 days and last 30 days
    last_7_days = now - timedelta(days=7)
    last_30_days = now - timedelta(days=30)

    # New users in last 7 and 30 days (users created in that period)
    new_users_7_days = User.query.filter(User.created_at >= last_7_days).count()
    new_users_30_days = User.query.filter(User.created_at >= last_30_days).count()

    # For now, use remark-based activity as proxy since we don't have user creation timestamps
    # Project activity (count actual remarks as activities)
    project_activity_7_days = len([r for r in remarks if r.timestamp and r.timestamp > last_7_days]) if remarks else 0
    project_activity_30_days = len([r for r in remarks if r.timestamp and r.timestamp > last_30_days]) if remarks else 0

    # Remarks added
    remarks_7_days = project_activity_7_days
    remarks_30_days = project_activity_30_days

    # Login activity - using actual login attempt data
    logins_7_days = LoginAttempt.query.filter(
        LoginAttempt.success == True,
        LoginAttempt.timestamp >= last_7_days
    ).count()
    logins_30_days = LoginAttempt.query.filter(
        LoginAttempt.success == True,
        LoginAttempt.timestamp >= last_30_days
    ).count()
    
    # Failed login attempts
    failed_logins_7_days = LoginAttempt.query.filter(
        LoginAttempt.success == False,
        LoginAttempt.timestamp >= last_7_days
    ).count()
    failed_logins_30_days = LoginAttempt.query.filter(
        LoginAttempt.success == False,
        LoginAttempt.timestamp >= last_30_days
    ).count()
    
    # Recent login activity
    recent_logins = LoginAttempt.query.order_by(LoginAttempt.timestamp.desc()).limit(10).all()

    # Build recent activity feed from real data
    now = dt.datetime.utcnow()
    recent_activities = []
    
    # Recent users
    recent_users = User.query.order_by(User.created_at.desc()).limit(5).all()
    for u in recent_users:
        if u.created_at:
            recent_activities.append({
                'icon': 'bi-person-plus',
                'icon_class': 'success',
                'title': f'New {u.role} registered: {u.first_name} {u.last_name}',
                'timestamp': u.created_at
            })
    
    # Recent groups created
    recent_groups_list = StudentGroup.query.order_by(StudentGroup.created_at.desc()).limit(5).all()
    for g in recent_groups_list:
        if g.created_at:
            recent_activities.append({
                'icon': 'bi-folder-plus',
                'icon_class': 'info',
                'title': f'Group created: {g.group_id} - {g.project_title}',
                'timestamp': g.created_at
            })
    
    # Recent vivas scheduled
    recent_vivas = Viva.query.order_by(Viva.created_at.desc()).limit(5).all()
    for v in recent_vivas:
        if v.created_at:
            recent_activities.append({
                'icon': 'bi-calendar-check',
                'icon_class': 'info',
                'title': f'Viva scheduled for {v.group.group_id} on {v.scheduled_date.strftime("%d-%m-%Y")}',
                'timestamp': v.created_at
            })
    
    # Recent remarks
    recent_remarks_list = Remark.query.order_by(Remark.timestamp.desc()).limit(5).all()
    for r in recent_remarks_list:
        if r.timestamp:
            teacher = User.query.get(r.teacher_id)
            group = StudentGroup.query.get(r.group_id)
            teacher_name = f'{teacher.first_name} {teacher.last_name}' if teacher else 'Unknown'
            group_name = group.group_id if group else 'Unknown'
            recent_activities.append({
                'icon': 'bi-chat-left-text',
                'icon_class': 'warning',
                'title': f'Remark by {teacher_name} on {group_name}',
                'timestamp': r.timestamp
            })
    
    # Recent failed logins
    recent_failed = LoginAttempt.query.filter_by(success=False).order_by(LoginAttempt.timestamp.desc()).limit(3).all()
    for lf in recent_failed:
        if lf.timestamp:
            recent_activities.append({
                'icon': 'bi-exclamation-triangle',
                'icon_class': 'warning',
                'title': f'Failed login attempt: {lf.email}',
                'timestamp': lf.timestamp
            })
    
    # Sort all by timestamp descending & take top 5
    recent_activities.sort(key=lambda x: x['timestamp'], reverse=True)
    recent_activities = recent_activities[:5]
    
    # Calculate time ago for each activity
    def time_ago(ts):
        if not ts:
            return 'Unknown'
        diff = now - ts
        seconds = diff.total_seconds()
        if seconds < 60:
            return 'Just now'
        elif seconds < 3600:
            mins = int(seconds // 60)
            return f'{mins} min{"s" if mins > 1 else ""} ago'
        elif seconds < 86400:
            hours = int(seconds // 3600)
            return f'{hours} hour{"s" if hours > 1 else ""} ago'
        elif seconds < 604800:
            days = int(seconds // 86400)
            return f'{days} day{"s" if days > 1 else ""} ago'
        else:
            return ts.strftime('%d %b %Y')
    
    for a in recent_activities:
        a['time_ago'] = time_ago(a['timestamp'])
    
    # System status - real checks
    try:
        db.session.execute(db.text('SELECT 1'))
        db_status = 'Connected'
        db_ok = True
    except Exception:
        db_status = 'Error'
        db_ok = False

    storage_pct = 0
    storage_used_gb = 0.0
    storage_total_gb = 0.0
    try:
        import shutil
        disk_target = UPLOAD_FOLDER if os.path.exists(UPLOAD_FOLDER) else BASE_DIR
        usage = shutil.disk_usage(disk_target)
        if usage.total > 0:
            storage_pct = round((usage.used / usage.total) * 100)
            storage_used_gb = round(usage.used / (1024 ** 3), 1)
            storage_total_gb = round(usage.total / (1024 ** 3), 1)
    except Exception:
        storage_pct = 0

    non_admin_users = [u for u in all_users if u.role != 'admin']
    viva_scheduled_count = Viva.query.filter_by(status='Scheduled').count()
    viva_completed_count = Viva.query.filter_by(status='Completed').count()
    viva_cancelled_count = Viva.query.filter_by(status='Cancelled').count()
    pending_proposals_count = ProjectProposal.query.filter_by(status='Pending').count()
    approved_proposals_count = ProjectProposal.query.filter_by(status='Approved').count()
    rejected_proposals_count = ProjectProposal.query.filter_by(status='Rejected').count()

    system_status = {
        'db_status': db_status,
        'db_ok': db_ok,
        'total_users': len(non_admin_users),
        'total_groups': len(projects),
        'total_vivas': Viva.query.count(),
        'pending_vivas': viva_scheduled_count,
        'storage_pct': storage_pct,
        'storage_used_gb': storage_used_gb,
        'storage_total_gb': storage_total_gb,
        'mail_configured': not app.config.get('MAIL_SUPPRESS_SEND', True),
        'total_submissions': Submission.query.count(),
        'pending_proposals': pending_proposals_count,
    }

    # Dashboard timeline widgets
    today_date = dt.date.today()
    upcoming_schedules = Viva.query.filter(
        Viva.status == 'Scheduled',
        Viva.scheduled_date >= today_date
    ).order_by(Viva.scheduled_date.asc(), Viva.scheduled_time.asc()).limit(4).all()

    recent_proposals = ProjectProposal.query.order_by(ProjectProposal.created_at.desc()).limit(2).all()
    recent_remarks_for_notifications = Remark.query.order_by(Remark.timestamp.desc()).limit(2).all()

    dashboard_notifications = []
    if pending_proposals_count > 0:
        dashboard_notifications.append({
            'icon': 'bi-file-earmark-text',
            'icon_class': 'primary',
            'title': f'{pending_proposals_count} project proposal(s) pending review',
            'subtitle': 'Needs coordinator/admin review',
            'time': 'Today'
        })

    if groups_without_supervisor_count > 0:
        dashboard_notifications.append({
            'icon': 'bi-person-exclamation',
            'icon_class': 'warning',
            'title': f'{groups_without_supervisor_count} group(s) need a supervisor',
            'subtitle': 'Unassigned FYP groups',
            'time': 'Action'
        })

    for proposal in recent_proposals:
        dashboard_notifications.append({
            'icon': 'bi-lightbulb',
            'icon_class': 'warning',
            'title': proposal.title,
            'subtitle': f"Proposal {proposal.status.lower()}",
            'time': proposal.created_at.strftime('%d %b %Y') if proposal.created_at else 'Recently'
        })

    for remark in recent_remarks_for_notifications:
        group_obj = StudentGroup.query.get(remark.group_id) if remark.group_id else None
        group_name = group_obj.group_id if group_obj else 'a group'
        dashboard_notifications.append({
            'icon': 'bi-chat-left-dots',
            'icon_class': 'success',
            'title': f'New supervisor feedback for {group_name}',
            'subtitle': 'Feedback updated',
            'time': remark.timestamp.strftime('%d %b %Y') if remark.timestamp else 'Recently'
        })

    dashboard_notifications = dashboard_notifications[:4]

    # Build rich Chart.js datasets for Admin Dashboard & Reports
    day_dates = [(today_date - timedelta(days=offset)) for offset in range(6, -1, -1)]
    day_labels = [d.strftime('%a %d') for d in day_dates]
    day_index = {d: idx for idx, d in enumerate(day_dates)}

    daily_logins_success = [0] * 7
    daily_logins_failed = [0] * 7
    recent_7d_attempts = LoginAttempt.query.filter(LoginAttempt.timestamp >= last_7_days).all()
    for attempt in recent_7d_attempts:
        if attempt.timestamp:
            idx = day_index.get(attempt.timestamp.date())
            if idx is not None:
                if attempt.success:
                    daily_logins_success[idx] += 1
                else:
                    daily_logins_failed[idx] += 1

    daily_new_users = [0] * 7
    for u in all_users:
        if u.created_at:
            idx = day_index.get(u.created_at.date())
            if idx is not None:
                daily_new_users[idx] += 1

    daily_remarks = [0] * 7
    for r in remarks:
        if r.timestamp:
            idx = day_index.get(r.timestamp.date())
            if idx is not None:
                daily_remarks[idx] += 1

    dept_stats = {}
    for u in non_admin_users:
        dept = (u.department or 'Unassigned').strip()
        if dept not in dept_stats:
            dept_stats[dept] = {'users': 0, 'projects': 0}
        dept_stats[dept]['users'] += 1
    for g in groups:
        dept = (g.supervisor.department.strip() if g.supervisor and g.supervisor.department else 'Unassigned')
        if dept not in dept_stats:
            dept_stats[dept] = {'users': 0, 'projects': 0}
        dept_stats[dept]['projects'] += 1
    sorted_depts = sorted(dept_stats.items(), key=lambda item: (item[1]['projects'] + item[1]['users']), reverse=True)[:7]

    progress_buckets = [0, 0, 0, 0]  # 0-25, 26-50, 51-75, 76-100
    for g in groups:
        prog = g.details.progress if getattr(g, 'details', None) and g.details.progress is not None else 0
        if prog <= 25:
            progress_buckets[0] += 1
        elif prog <= 50:
            progress_buckets[1] += 1
        elif prog <= 75:
            progress_buckets[2] += 1
        else:
            progress_buckets[3] += 1

    admin_chart_data = {
        'activity': {
            'labels': day_labels,
            'logins_success': daily_logins_success,
            'logins_failed': daily_logins_failed,
            'new_users': daily_new_users,
            'remarks': daily_remarks,
        },
        'project_statuses': {
            'labels': ['Pending', 'Accepted', 'Conditionally Accepted', 'Deferred', 'Completed'],
            'values': [pending_count, accepted_count, conditional_count, deferred_count, completed],
        },
        'user_roles': {
            'labels': ['Students', 'Supervisors', 'Coordinators'],
            'values': [len(all_students), len(supervisors), len(teachers)],
        },
        'departments': {
            'labels': [d[0] for d in sorted_depts],
            'projects': [d[1]['projects'] for d in sorted_depts],
            'users': [d[1]['users'] for d in sorted_depts],
        },
        'progress_buckets': {
            'labels': ['0–25%', '26–50%', '51–75%', '76–100%'],
            'values': progress_buckets,
        },
        'vivas': {
            'labels': ['Scheduled', 'Completed', 'Cancelled'],
            'values': [viva_scheduled_count, viva_completed_count, viva_cancelled_count],
        },
        'proposals': {
            'labels': ['Pending', 'Approved', 'Rejected'],
            'values': [pending_proposals_count, approved_proposals_count, rejected_proposals_count],
        },
    }

    # Load persisted admin UI settings if present
    admin_settings = {
        'systemName': 'FYP Management System',
        'timezone': 'UTC',
        'smtpServer': app.config.get('MAIL_SERVER', ''),
        'smtpPort': app.config.get('MAIL_PORT', 587),
        'smtpUsername': app.config.get('MAIL_USERNAME') or '',
        'emailFrom': app.config.get('MAIL_DEFAULT_SENDER') or '',
        'sessionTimeout': 60,
        'loginAttempts': 5,
    }
    try:
        settings_file = os.path.join(BACKEND_DIR, 'instance', 'admin_settings.json')
        if os.path.exists(settings_file):
            with open(settings_file, 'r', encoding='utf-8') as sf:
                saved_settings = json.load(sf)
                if isinstance(saved_settings, dict):
                    admin_settings.update(saved_settings)
    except Exception:
        pass

    # Trends calculation: compare last 7 days vs the 7 days before that (days 8-14)
    def calculate_trend(current_period, previous_period):
        if previous_period == 0:
            return 100 if current_period > 0 else 0
        return int(((current_period - previous_period) / previous_period) * 100)

    last_14_days = now - timedelta(days=14)
    
    # Login trends (week over week)
    logins_prev_week = LoginAttempt.query.filter(
        LoginAttempt.success == True,
        LoginAttempt.timestamp >= last_14_days,
        LoginAttempt.timestamp < last_7_days
    ).count()
    login_trend = calculate_trend(logins_7_days, logins_prev_week)
    
    # User trends
    new_users_prev_week = User.query.filter(
        User.created_at >= last_14_days,
        User.created_at < last_7_days
    ).count()
    user_trend = calculate_trend(new_users_7_days, new_users_prev_week)
    
    # Project activity trends
    project_activity_prev_week = len([r for r in remarks if r.timestamp and r.timestamp >= last_14_days and r.timestamp < last_7_days]) if remarks else 0
    project_trend = calculate_trend(project_activity_7_days, project_activity_prev_week)
    
    # Remarks trends
    remarks_prev_week = project_activity_prev_week
    remarks_trend = calculate_trend(remarks_7_days, remarks_prev_week)
    
    return render_template('dashboard_admin_modern.html', 
                          total_users=len(non_admin_users),
                          total_projects=total_projects,
                          total_groups=len(projects),
                          total_groups_count=total_groups_count,
                          active_groups_count=active_groups_count,
                          completed_groups_count=completed_groups_count,
                          groups_without_supervisor_count=groups_without_supervisor_count,
                          ongoing_projects=ongoing_projects,
                          completed_projects=completed_projects,
                          rejected_projects=rejected_projects,
                          can_create_users=True,
                          can_create_projects=False,
                          project_groups=project_groups,
                          project_search_query=project_search_query,
                          project_department_filter=project_department_filter,
                          project_status_filter=project_status_filter,
                          project_semester_filter=project_semester_filter,
                          project_departments=project_departments,
                          project_semesters=project_semesters,
                          groups_filtered=filtered_groups,
                          group_department_filter=group_department_filter,
                          group_status_filter=group_status_filter,
                          group_semester_filter=group_semester_filter,
                          group_departments=group_departments,
                          group_semesters=group_semesters,
                          users=users,
                          pagination=users_paginated,
                          students=students,
                          all_students_count=len(all_students),
                          teachers=teachers,
                          supervisors=supervisors,
                          admins=admins,
                          projects=projects,
                          groups=groups,
                          remarks=remarks,
                          search_query=search_query,
                          role_filter=role_filter,
                          on_track=on_track,
                          at_risk=at_risk,
                          delayed=delayed,
                          completed=completed,
                          pending_count=pending_count,
                          accepted_count=accepted_count,
                          conditional_count=conditional_count,
                          deferred_count=deferred_count,
                          # System usage analytics data
                          logins_7_days=logins_7_days,
                          logins_30_days=logins_30_days, 
                          new_users_7_days=new_users_7_days,
                          new_users_30_days=new_users_30_days,
                          project_activity_7_days=project_activity_7_days,
                          project_activity_30_days=project_activity_30_days,
                          remarks_7_days=remarks_7_days,
                          remarks_30_days=remarks_30_days,
                          login_trend=login_trend,
                          user_trend=user_trend,
                          project_trend=project_trend,
                          remarks_trend=remarks_trend,
                          failed_logins_7_days=failed_logins_7_days,
                          failed_logins_30_days=failed_logins_30_days,
                          recent_logins=recent_logins,
                          recent_activities=recent_activities,
                          upcoming_schedules=upcoming_schedules,
                          dashboard_notifications=dashboard_notifications,
                          dashboard_now=dt.datetime.now(),
                          system_status=system_status,
                          admin_chart_data=admin_chart_data,
                          admin_settings=admin_settings,
                          teacher_usernames=TeacherUsername.query.order_by(TeacherUsername.created_at.desc()).all(),
                          resources=Resource.query.order_by(Resource.created_at.desc()).all())

@app.route('/dashboard_supervisor')
@login_required
def dashboard_supervisor():
    if current_user.role != "supervisor":
        flash("Access denied.")
        return redirect(url_for('dashboard'))
    
    # Import datetime as dt to avoid shadowing issues
    import datetime as dt
    
    # Get only this supervisor's approved groups
    student_groups = StudentGroup.query.filter_by(supervisor_id=current_user.id).all()
    visible_groups = []
    for group in student_groups:
        latest_proposal = ProjectProposal.query.filter_by(group_id=group.id).order_by(ProjectProposal.created_at.desc()).first()
        if latest_proposal and latest_proposal.status == 'Approved':
            visible_groups.append(group)

    student_groups = visible_groups
    
    # Get all remarks from teachers for their groups
    all_remarks = []
    for group in student_groups:
        latest_submission = Submission.query.filter_by(group_id=group.id).order_by(Submission.created_at.desc()).first()
        submission_type = latest_submission.submission_type if latest_submission else 'General'
        remarks = Remark.query.filter_by(group_id=group.id).order_by(Remark.timestamp.desc()).all()
        for remark in remarks:
            teacher = User.query.get(remark.teacher_id)
            student_name = None
            if remark.student_id:
                student = User.query.get(remark.student_id)
                if student:
                    student_name = f"{student.first_name} {student.last_name}"
            if teacher:
                content_lower = (remark.content or '').lower()
                if any(word in content_lower for word in ['good', 'excellent', 'well done', 'positive', 'approved', 'strong']):
                    remark_type = 'Positive'
                elif any(word in content_lower for word in ['needs', 'improve', 'poor', 'incomplete', 'rework', 'issue', 'delay']):
                    remark_type = 'Needs Improvement'
                else:
                    remark_type = 'General'

                # Load student replies for this remark so supervisors can review them
                responses = RemarkResponse.query.filter_by(remark_id=remark.id).order_by(RemarkResponse.timestamp.asc()).all()
                response_list = []
                for response in responses:
                    responder = User.query.get(response.responder_id)
                    response_list.append({
                        'id': response.id,
                        'content': response.content,
                        'timestamp': response.timestamp,
                        'student_name': f"{responder.first_name} {responder.last_name}" if responder else 'Student'
                    })

                all_remarks.append({
                    'id': remark.id,
                    'content': remark.content,
                    'teacher_name': f"{teacher.first_name} {teacher.last_name}",
                    'timestamp': remark.timestamp,
                    'group_id': group.group_id,
                    'project_title': group.project_title,
                    'student_name': student_name,
                    'submission_type': submission_type,
                    'remark_type': remark_type,
                    'responses': response_list
                })

    # Sort remarks by most recent first
    all_remarks.sort(key=lambda r: r['timestamp'] or dt.datetime.min, reverse=True)

    # Get counts used in the remarks summary cards
    positive_remarks_count = sum(1 for r in all_remarks if r['remark_type'] == 'Positive')
    needs_improvement_count = sum(1 for r in all_remarks if r['remark_type'] == 'Needs Improvement')
    recent_remarks_count = sum(1 for r in all_remarks if r['timestamp'] and r['timestamp'] >= dt.datetime.utcnow() - timedelta(days=7))
    submission_types = sorted({r['submission_type'] for r in all_remarks if r.get('submission_type')})

    # Get milestones for all supervised groups (kept for cordinator)
    group_ids = [g.id for g in student_groups]

    # Get vivas for supervised groups
    all_vivas = Viva.query.filter(Viva.group_id.in_(group_ids)).order_by(Viva.scheduled_date.asc()).all() if group_ids else []
    
    # Get project statuses
    all_project_statuses = {ps.group_id: ps for ps in ProjectStatus.query.filter(ProjectStatus.group_id.in_(group_ids)).all()} if group_ids else {}

    # Evaluation metrics for supervisor dashboard
    total_eval_projects = len(student_groups)
    completed_evaluations = sum(1 for g in student_groups if all_project_statuses.get(g.id) and all_project_statuses[g.id].status != 'Pending')
    pending_evaluations = sum(1 for g in student_groups if not all_project_statuses.get(g.id) or all_project_statuses[g.id].status == 'Pending')
    avg_progress = 0

    # Get the latest proposal status for supervised groups
    group_proposal_statuses = {}
    if group_ids:
        proposals = ProjectProposal.query.filter(ProjectProposal.group_id.in_(group_ids)).order_by(ProjectProposal.group_id, ProjectProposal.created_at.desc()).all()
        for proposal in proposals:
            if proposal.group_id not in group_proposal_statuses:
                group_proposal_statuses[proposal.group_id] = proposal

    # Get project details (progress)
    all_project_details = {pd.group_id: pd for pd in ProjectDetails.query.filter(ProjectDetails.group_id.in_(group_ids)).all()} if group_ids else {}
    if student_groups:
        avg_progress = round(
            sum(
                (
                    all_project_details.get(g.id).progress
                    if all_project_details.get(g.id) is not None and all_project_details.get(g.id).progress is not None
                    else 0
                )
                for g in student_groups
            ) / len(student_groups)
        )
    
    # Get submissions for supervised groups
    all_submissions = Submission.query.filter(Submission.group_id.in_(group_ids)).order_by(Submission.created_at.desc()).all() if group_ids else []
    awaiting_review_count = sum(1 for s in all_submissions if s.status in ('Submitted', 'Reviewed'))
    approved_submissions_count = sum(1 for s in all_submissions if s.status == 'Approved')
    needs_revision_count = sum(1 for s in all_submissions if s.status == 'Rejected')
    submission_type_options = sorted({s.submission_type for s in all_submissions if s.submission_type})
    
    # Find group leaders so supervisor can see leader names in the submission table
    group_leaders = {}
    if group_ids:
        leader_members = GroupMember.query.filter(GroupMember.group_id.in_(group_ids), GroupMember.is_leader == True).all()
        for member in leader_members:
            if member.group_id not in group_leaders and member.user:
                group_leaders[member.group_id] = f"{member.user.first_name} {member.user.last_name}"

    # Get assigned works for supervised groups
    all_assigned_works = AssignedWork.query.filter(AssignedWork.group_id.in_(group_ids)).order_by(AssignedWork.created_at.desc()).all() if group_ids else []
    
    # Auto-mark overdue works
    for work in all_assigned_works:
        if work.is_overdue and work.status == 'Pending':
            work.status = 'Overdue'
    db.session.commit()

    # Build a dict of group members for the assign-work form
    group_members = {}
    for g in student_groups:
        members = GroupMember.query.filter_by(group_id=g.id).all()
        group_members[g.id] = [{'id': m.user_id, 'name': f"{m.user.first_name} {m.user.last_name}"} for m in members]

    # Department coordinator contact for Supervisor quick contact link
    dept_coordinator = None
    if current_user.department:
        dept_l = current_user.department.strip().lower()
        for c in User.query.filter(User.role.in_(['cordinator', 'teacher'])).all():
            if c.department and c.department.strip().lower() == dept_l:
                dept_coordinator = c
                break
    if not dept_coordinator:
        dept_coordinator = User.query.filter(User.role.in_(['cordinator', 'teacher'])).first()

    # Build real recent activity & upcoming deadlines for Supervisor
    recent_supervisor_activity = []
    for sub in all_submissions[:5]:
        grp = StudentGroup.query.get(sub.group_id)
        recent_supervisor_activity.append({
            'title': f"{grp.group_id if grp else 'Group'}: {sub.title}",
            'subtitle': f"Submission ({sub.status})",
            'timestamp': sub.created_at,
            'icon': 'bi-file-earmark-arrow-up',
            'color': 'primary'
        })
    for rm in all_remarks[:5]:
        recent_supervisor_activity.append({
            'title': f"{rm['group_id']}: Remark added",
            'subtitle': (rm['content'] or '')[:70],
            'timestamp': rm['timestamp'],
            'icon': 'bi-chat-left-text',
            'color': 'success'
        })
    recent_supervisor_activity.sort(key=lambda x: x['timestamp'] or dt.datetime.min, reverse=True)
    recent_supervisor_activity = recent_supervisor_activity[:6]

    today_d = dt.date.today()
    upcoming_supervisor_deadlines = []
    for w in all_assigned_works:
        if w.due_date and w.status != 'Completed':
            days_left = (w.due_date - today_d).days
            grp = StudentGroup.query.get(w.group_id)
            upcoming_supervisor_deadlines.append({
                'title': w.title,
                'group_id': grp.group_id if grp else 'Group',
                'due_date': w.due_date.strftime('%d %b %Y'),
                'days_left': days_left,
                'status': w.status,
                'priority': w.priority or 'Medium'
            })
    upcoming_supervisor_deadlines.sort(key=lambda x: x['days_left'])
    upcoming_supervisor_deadlines = upcoming_supervisor_deadlines[:5]

    # Build interactive Chart.js datasets for Supervisor dashboard
    task_status_map = {'Pending': 0, 'In Progress': 0, 'Submitted': 0, 'Completed': 0, 'Overdue': 0, 'Needs Revision': 0}
    for w in all_assigned_works:
        st = w.status if w.status in task_status_map else 'Pending'
        task_status_map[st] += 1

    sub_status_map = {'Submitted': 0, 'Reviewed': 0, 'Approved': 0, 'Rejected': 0}
    for s in all_submissions:
        st = s.status if s.status in sub_status_map else 'Submitted'
        sub_status_map[st] += 1

    supervisor_chart_data = {
        'group_progress': {
            'labels': [g.group_id for g in student_groups],
            'values': [
                all_project_details[g.id].progress if (g.id in all_project_details and all_project_details[g.id].progress is not None) else 0
                for g in student_groups
            ]
        },
        'task_statuses': {
            'labels': list(task_status_map.keys()),
            'values': list(task_status_map.values())
        },
        'submission_statuses': {
            'labels': list(sub_status_map.keys()),
            'values': list(sub_status_map.values())
        }
    }

    return render_template('dashboard_supervisor.html', 
                           supervised_groups=student_groups,
                           all_remarks=all_remarks,
                           positive_remarks_count=positive_remarks_count,
                           needs_improvement_count=needs_improvement_count,
                           recent_remarks_count=recent_remarks_count,
                           submission_types=submission_types,
                           total_eval_projects=total_eval_projects,
                           completed_evaluations=completed_evaluations,
                           pending_evaluations=pending_evaluations,
                           avg_progress=avg_progress,
                           all_vivas=all_vivas,
                           all_project_statuses=all_project_statuses,
                           group_proposal_statuses=group_proposal_statuses,
                           all_project_details=all_project_details,
                           all_submissions=all_submissions,
                           awaiting_review_count=awaiting_review_count,
                           approved_submissions_count=approved_submissions_count,
                           needs_revision_count=needs_revision_count,
                           submission_type_options=submission_type_options,
                           group_leaders=group_leaders,
                           all_assigned_works=all_assigned_works,
                           group_members=group_members,
                           dept_coordinator=dept_coordinator,
                           recent_supervisor_activity=recent_supervisor_activity,
                           upcoming_supervisor_deadlines=upcoming_supervisor_deadlines,
                           supervisor_chart_data=supervisor_chart_data,
                           resources=Resource.query.order_by(Resource.created_at.desc()).all())

@app.route('/supervisor/export_report', methods=['GET'])
@login_required
def supervisor_export_report():
    """Export supervised groups report as CSV."""
    if current_user.role != 'supervisor':
        flash('Access denied.', 'danger')
        return redirect(url_for('dashboard'))

    import csv, io
    groups = StudentGroup.query.filter_by(supervisor_id=current_user.id).all()
    approved_groups = []
    for g in groups:
        lp = ProjectProposal.query.filter_by(group_id=g.id).order_by(ProjectProposal.created_at.desc()).first()
        if lp and lp.status == 'Approved':
            approved_groups.append(g)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(['Group ID', 'Project Title', 'Members', 'Progress (%)', 'Evaluation Status', 'Tasks Total', 'Tasks Completed', 'Submissions'])
    for g in approved_groups:
        members = ', '.join(f"{m.user.first_name} {m.user.last_name}" for m in g.members if m.user)
        prog = g.details.progress if g.details and g.details.progress is not None else 0
        ps = ProjectStatus.query.filter_by(group_id=g.id).order_by(ProjectStatus.created_at.desc()).first()
        status = ps.status if ps else 'Pending'
        works = AssignedWork.query.filter_by(group_id=g.id).all()
        done_works = sum(1 for w in works if w.status == 'Completed')
        subs = Submission.query.filter_by(group_id=g.id).count()
        writer.writerow([g.group_id, g.project_title, members, prog, status, len(works), done_works, subs])

    timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    return app.response_class(
        buf.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=supervisor_groups_report_{timestamp}.csv'}
    )

@app.route('/dashboard/student')
@role_required('student')
def dashboard_student():
    # Import datetime as dt to avoid shadowing issues
    import datetime as dt
    from datetime import timedelta
    
    # Get today's and tomorrow's day names
    today = dt.datetime.now().strftime('%A')
    tomorrow = (dt.datetime.now() + timedelta(days=1)).strftime('%A')
    
    # Get the student's group if they're assigned to one
    student_group_membership = GroupMember.query.filter_by(user_id=current_user.id).first()
    student_group = None
    
    if student_group_membership:
        student_group = StudentGroup.query.get(student_group_membership.group_id)
    
    # Get the supervisor for the group
    supervisor = None
    if student_group and student_group.supervisor_id:
        supervisor = User.query.get(student_group.supervisor_id)
    
    # Get remarks/feedback strictly for this student's own group (no cross-group leakage)
    remarks = []
    if student_group:
        own_group_filter = db.and_(
            Remark.group_id == student_group.id,
            db.or_(Remark.student_id == None, Remark.student_id == current_user.id)
        )
        remarks = Remark.query.filter(own_group_filter).order_by(Remark.timestamp.desc()).all()

    # Compute student remark categories and summary counts for the remarks tab
    student_remarks = []
    total_remarks = len(remarks)
    positive_remarks_count = 0
    suggestion_remarks_count = 0
    submission_remarks_count = 0
    positive_keywords = ['good', 'excellent', 'well done', 'positive', 'approved', 'strong', 'great', 'nice', 'successful']
    suggestion_keywords = ['needs', 'improve', 'poor', 'incomplete', 'rework', 'issue', 'delay', 'suggest', 'recommend', 'better']
    submission_keywords = ['submission', 'submitted', 'document', 'report', 'srs', 'proposal', 'file']

    for remark in remarks:
        content = (remark.content or '').strip()
        content_lower = content.lower()
        if any(word in content_lower for word in positive_keywords):
            remark_type = 'Positive'
            positive_remarks_count += 1
            badge_class = 'success'
            badge_label = 'Positive'
        elif any(word in content_lower for word in suggestion_keywords):
            remark_type = 'Suggestion'
            suggestion_remarks_count += 1
            badge_class = 'warning'
            badge_label = 'Suggestion'
        else:
            remark_type = 'General'
            badge_class = 'secondary'
            badge_label = 'General Remark'

        is_submission_remark = any(word in content_lower for word in submission_keywords)
        if is_submission_remark:
            submission_remarks_count += 1
            if remark_type == 'General':
                badge_class = 'info'
                badge_label = 'Submission Remark'
            elif remark_type == 'Suggestion':
                badge_label = 'Submission Suggestion'
            elif remark_type == 'Positive':
                badge_label = 'Submission Feedback'

        # Get responses for this remark
        responses = RemarkResponse.query.filter_by(remark_id=remark.id).order_by(RemarkResponse.timestamp.asc()).all()
        remark_responses = []
        for response in responses:
            student = User.query.get(response.responder_id)
            student_name = f"{student.first_name} {student.last_name}" if student else "Unknown Student"
            remark_responses.append({
                'id': response.id,
                'student_name': student_name,
                'content': response.content,
                'timestamp': response.timestamp
            })

        teacher_display = f"{remark.teacher.first_name} {remark.teacher.last_name}" if remark.teacher else 'Supervisor'
        student_remarks.append({
            'id': remark.id,
            'teacher_name': teacher_display,
            'student_target': True if remark.student_id else False,
            'remarks_to': 'Individual' if remark.student_id else 'Group',
            'timestamp': remark.timestamp,
            'content': content,
            'remark_type': remark_type,
            'badge_label': badge_label,
            'badge_class': badge_class,
            'is_submission_remark': is_submission_remark,
            'search_text': f"{teacher_display.lower()} {content_lower}",
            'responses': remark_responses
        })

    # Get all room schedules (all classes)
    room_schedules = RoomSchedule.query.all()
    
    # Get all time slots and rooms for reference
    time_slots = {ts.id: ts for ts in TimeSlot.query.all()}
    rooms = {r.id: r for r in Room.query.all()}
    
    # Get teacher information for each schedule
    teacher_schedules = TeacherSchedule.query.all()
    teacher_map = {}
    for ts in teacher_schedules:
        key = f"{ts.time_slot_id}"
        teacher = User.query.get(ts.teacher_id)
        if teacher:
            teacher_map[key] = {
                'name': f"{teacher.first_name} {teacher.last_name}",
                'subject': ts.subject
            }
    
    # Organize schedules by day for easier rendering
    days = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
    schedules_by_day = {day: [] for day in days}
    now_time = dt.datetime.now().time()

    for schedule in room_schedules:
        if schedule.time_slot_id in time_slots and schedule.room_id in rooms:
            time_slot = time_slots[schedule.time_slot_id]
            if time_slot.day not in schedules_by_day:
                continue
            room = rooms[schedule.room_id]

            # Get teacher info if available
            teacher_info = teacher_map.get(f"{schedule.time_slot_id}", None)
            teacher_name = teacher_info['name'] if teacher_info else "No teacher assigned"
            subject = teacher_info['subject'] if teacher_info else schedule.class_name

            sched_status = 'Upcoming'
            try:
                st_t = dt.datetime.strptime(time_slot.start_time.strip(), '%H:%M').time()
                en_t = dt.datetime.strptime(time_slot.end_time.strip(), '%H:%M').time()
                if st_t <= now_time <= en_t:
                    sched_status = 'Ongoing'
                elif now_time > en_t:
                    sched_status = 'Completed'
            except ValueError:
                sched_status = 'Upcoming'

            schedules_by_day[time_slot.day].append({
                'id': schedule.id,
                'time': f"{time_slot.start_time} - {time_slot.end_time}",
                'class_name': schedule.class_name,
                'room': room.name,
                'teacher': teacher_name,
                'subject': subject,
                'status': sched_status
            })
    
    # Sort each day's schedules by time
    for day in days:
        schedules_by_day[day].sort(key=lambda x: x['time'])
    
    # Get progress for student's group
    project_progress = 0
    project_description = None
    if student_group:
        # Get real progress from ProjectDetails
        details = ProjectDetails.query.filter_by(group_id=student_group.id).first()
        if details:
            project_progress = details.progress
            project_description = details.description
        project_description = project_description or student_group.project_description

    # Get student's submissions
    submissions = []
    if student_group:
        submissions = Submission.query.filter_by(group_id=student_group.id, student_id=current_user.id).order_by(Submission.created_at.desc()).all()

    # Get assigned works for this student
    assigned_works = []
    upcoming_deadlines = []
    if student_group:
        assigned_works = AssignedWork.query.filter(
            AssignedWork.group_id == student_group.id,
            db.or_(AssignedWork.assigned_to == current_user.id, AssignedWork.assigned_to == None)
        ).order_by(db.case((AssignedWork.due_date == None, 1), else_=0), AssignedWork.due_date.asc(), AssignedWork.created_at.desc()).all()
        # Auto-mark overdue and collect upcoming deadlines
        today_date = dt.date.today()
        for w in assigned_works:
            if w.is_overdue and w.status == 'Pending':
                w.status = 'Overdue'
            if w.due_date:
                days_left = (w.due_date - today_date).days
                w.days_left = days_left
                w.due_label = f"{abs(days_left)} day{'s' if abs(days_left) != 1 else ''} {'left' if days_left >= 0 else 'overdue'}"
                upcoming_deadlines.append({
                    'title': w.title,
                    'due_date': w.due_date.strftime('%d %b %Y'),
                    'days_left': days_left,
                    'label': w.due_label,
                    'status': w.status,
                    'work_type': w.work_type,
                    'due_date_obj': w.due_date
                })
            else:
                w.days_left = None
                w.due_label = None
        upcoming_deadlines.sort(key=lambda x: x['due_date_obj'])
        upcoming_deadlines = upcoming_deadlines[:4]
        db.session.commit()

        assigned_work_total = len(assigned_works)
        assigned_work_pending = sum(1 for w in assigned_works if w.status in ('Pending', 'In Progress'))
        assigned_work_completed = sum(1 for w in assigned_works if w.status == 'Completed')
        assigned_work_overdue = sum(1 for w in assigned_works if w.status == 'Overdue')
        assigned_work_statuses = sorted({w.status for w in assigned_works if w.status})
        assigned_work_priorities = sorted({w.priority for w in assigned_works if w.priority})
    else:
        assigned_work_total = 0
        assigned_work_pending = 0
        assigned_work_completed = 0
        assigned_work_overdue = 0
        assigned_work_statuses = []
        assigned_work_priorities = []

    # Build recent activity from remarks and submissions
    recent_activity = []
    if student_group:
        for sub in submissions:
            recent_activity.append({
                'type': 'submission',
                'title': sub.title,
                'message': f"You uploaded {sub.submission_type or 'a document'}",
                'details': sub.description or sub.original_filename,
                'timestamp': sub.created_at,
                'icon': 'bi-cloud-arrow-up'
            })

    for remark in remarks:
        sender = remark.teacher.first_name if remark.teacher else 'Supervisor'
        recent_activity.append({
            'type': 'remark',
            'title': f"Remark from {sender}",
            'message': 'New supervisor remark received',
            'details': remark.content,
            'timestamp': remark.timestamp or dt.datetime.utcnow(),
            'icon': 'bi-chat-left-text'
        })

    recent_activity.sort(key=lambda x: x['timestamp'], reverse=True)
    
    group_members = []
    latest_remark = None
    project_milestones = []
    project_started_on = None
    project_documents = []
    if student_group:
        group_members = GroupMember.query.filter_by(group_id=student_group.id).all()
        latest_remark = remarks[0] if remarks else None
        project_milestones = ProjectMilestone.query.filter_by(group_id=student_group.id).order_by(ProjectMilestone.due_date.asc()).all()
        project_started_on = student_group.created_at.strftime('%d %b %Y') if student_group.created_at else None
        project_documents = submissions[:4]

    # Check if student is a group leader
    is_group_leader = False
    if student_group_membership and student_group_membership.is_leader:
        is_group_leader = True

    # Student vivas, project evaluation status, group proposals, notifications & charts
    student_vivas = []
    latest_project_status = None
    group_proposals = []
    if student_group:
        student_vivas = Viva.query.filter_by(group_id=student_group.id).order_by(Viva.scheduled_date.asc(), Viva.scheduled_time.asc()).all()
        latest_project_status = ProjectStatus.query.filter_by(group_id=student_group.id).order_by(ProjectStatus.created_at.desc()).first()
        group_proposals = ProjectProposal.query.filter_by(group_id=student_group.id).order_by(ProjectProposal.created_at.desc()).all()

    student_notifications = Notification.query.filter_by(user_id=current_user.id).order_by(Notification.created_at.desc()).limit(8).all()
    unread_notifications_count = sum(1 for n in student_notifications if not n.is_read)

    work_status_counts = {'Completed': 0, 'In Progress': 0, 'Submitted': 0, 'Pending': 0, 'Overdue': 0}
    for w in assigned_works:
        k = w.status if w.status in work_status_counts else 'Pending'
        work_status_counts[k] += 1

    sub_status_counts = {'Approved': 0, 'Reviewed': 0, 'Submitted': 0, 'Rejected': 0}
    for s in submissions:
        k = s.status if s.status in sub_status_counts else 'Submitted'
        sub_status_counts[k] += 1

    student_chart_data = {
        'progress': int(project_progress or 0),
        'tasks': {
            'labels': list(work_status_counts.keys()),
            'values': list(work_status_counts.values())
        },
        'submissions': {
            'labels': list(sub_status_counts.keys()),
            'values': list(sub_status_counts.values())
        }
    }

    return render_template(
        'dashboard_student.html',
        student_group=student_group,
        supervisor=supervisor,
        remarks=remarks,
        group_members=group_members,
        latest_remark=latest_remark,
        project_milestones=project_milestones,
        project_description=project_description,
        project_started_on=project_started_on,
        project_documents=project_documents,
        today_schedules=schedules_by_day.get(today, []),
        tomorrow_schedules=schedules_by_day.get(tomorrow, []),
        today=today,
        tomorrow=tomorrow,
        project_progress=project_progress,
        submissions=submissions,
        assigned_works=assigned_works,
        assigned_work_total=assigned_work_total,
        assigned_work_pending=assigned_work_pending,
        assigned_work_completed=assigned_work_completed,
        assigned_work_overdue=assigned_work_overdue,
        assigned_work_statuses=assigned_work_statuses,
        assigned_work_priorities=assigned_work_priorities,
        upcoming_deadlines=upcoming_deadlines,
        recent_activity=recent_activity,
        student_remarks=student_remarks,
        total_remarks=total_remarks,
        positive_remarks_count=positive_remarks_count,
        suggestion_remarks_count=suggestion_remarks_count,
        submission_remarks_count=submission_remarks_count,
        student_vivas=student_vivas,
        latest_project_status=latest_project_status,
        group_proposals=group_proposals,
        student_notifications=student_notifications,
        unread_notifications_count=unread_notifications_count,
        student_chart_data=student_chart_data,
        current_user=current_user,
        is_group_leader=is_group_leader,
        resources=Resource.query.order_by(Resource.created_at.desc()).all()
    )

@app.route('/admin/db')
@role_required('admin')
def admin_db():
    users = User.query.all()
    return render_template('admin_db.html', users=users)

@app.route('/add_remark', methods=['POST'])
@login_required
def add_remark():
    if current_user.role not in ("cordinator", "teacher", "admin", "supervisor"):
        flash("Access denied.")
        return redirect(url_for('index'))
    
    group_id = request.form.get('group_id')
    student_id = request.form.get('student_id')  # Optional: specific student
    content = request.form.get('content')
    
    try:
        group = StudentGroup.query.filter_by(id=group_id).first()
        if not group:
            flash("Group not found", 'danger')
            return redirect(url_for('dashboard'))
        
        # Supervisors can only remark on their own groups
        if current_user.role == 'supervisor' and group.supervisor_id != current_user.id:
            flash("You can only send remarks to your own groups", 'danger')
            return redirect(url_for('dashboard'))
        
        if not content or len(str(content).strip()) == 0:
            flash("Remark content cannot be empty", 'danger')
            return redirect(url_for('dashboard'))
        
        # Validate student_id if provided
        target_student_id = None
        if student_id and student_id.strip():
            target_student_id = int(student_id)
            # Verify this student is a member of the selected group
            member = GroupMember.query.filter_by(user_id=target_student_id, group_id=group.id).first()
            if not member:
                flash("Selected student is not a member of this group", 'danger')
                return redirect(url_for('dashboard'))
        
        new_remark = Remark(
            content=content,
            teacher_id=current_user.id,
            group_id=group.id,
            student_id=target_student_id
        )
        
        db.session.add(new_remark)
        db.session.commit()
        
        if target_student_id:
            student = User.query.get(target_student_id)
            logger.info(f"Remark added by {current_user.email} for student {student.email} in group {group.group_id}")
        else:
            logger.info(f"Remark added by {current_user.email} for group {group.group_id}")

        # Emit real-time update to group members in the target room
        try:
            payload = {
                'remark_id': new_remark.id,
                'group_id': group.id,
                'teacher_id': current_user.id,
                'student_id': target_student_id,
                'content': new_remark.content,
                'timestamp': new_remark.timestamp.isoformat() if new_remark.timestamp else None
            }
            group_members = GroupMember.query.filter_by(group_id=group.id).all()
            for member in group_members:
                socketio.emit('remark_received', payload, room=f"user_{member.user_id}")
        except Exception as e:
            logger.error(f"Error emitting remark_received event: {e}")

        flash("Remark added successfully", 'success')
        return redirect(url_for('dashboard'))
    
    except ValueError as ve:
        db.session.rollback()
        logger.error(f"Validation error adding remark: {str(ve)}")
        flash(f"Error adding remark: {str(ve)}", 'danger')
        return redirect(url_for('dashboard'))
    except Exception as e:
        db.session.rollback()
        logger.error(f"Unexpected error adding remark: {str(e)}")
        flash(f"Unexpected error: {str(e)}", 'danger')
        return redirect(url_for('dashboard'))

@app.route('/add_remark_response', methods=['POST'])
@login_required
def add_remark_response():
    if current_user.role not in ("student",):
        flash("Access denied.")
        return redirect(url_for('dashboard'))
    
    remark_id = request.form.get('remark_id')
    content = request.form.get('content')
    
    try:
        remark = Remark.query.filter_by(id=remark_id).first()
        if not remark:
            flash("Remark not found", 'danger')
            return redirect(url_for('dashboard'))
        
        # Check if student is part of the group this remark belongs to
        student_group_membership = GroupMember.query.filter_by(user_id=current_user.id, group_id=remark.group_id).first()
        if not student_group_membership:
            flash("You can only respond to remarks for your own group", 'danger')
            return redirect(url_for('dashboard'))
        
        if not content or len(str(content).strip()) == 0:
            flash("Response content cannot be empty", 'danger')
            return redirect(url_for('dashboard'))
        
        new_response = RemarkResponse(
            content=content,
            remark_id=remark.id,
            responder_id=current_user.id
        )
        
        db.session.add(new_response)
        db.session.commit()
        
        try:
            group = StudentGroup.query.get(remark.group_id)
            if group and group.supervisor_id:
                payload = {
                    'remark_id': remark.id,
                    'response_id': new_response.id,
                    'group_id': remark.group_id,
                    'responder_id': current_user.id,
                    'content': new_response.content,
                    'timestamp': new_response.timestamp.isoformat() if new_response.timestamp else None
                }
                socketio.emit('remark_response_received', payload, room=f"user_{group.supervisor_id}")
        except Exception as e:
            logger.error(f"Error emitting remark_response_received event: {e}")

        logger.info(f"Remark response added by {current_user.email} to remark {remark.id}")
        flash("Response added successfully", 'success')
        return redirect(url_for('dashboard'))
    
    except Exception as e:
        db.session.rollback()
        logger.error(f"Unexpected error adding remark response: {str(e)}")
        flash(f"Unexpected error: {str(e)}", 'danger')
        return redirect(url_for('dashboard'))

# ========== SUBMISSION ROUTES ==========

@app.route('/student/submit_work', methods=['POST'])
@login_required
def student_submit_work():
    if current_user.role != 'student':
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))
    
    # Check if student is in a group
    membership = GroupMember.query.filter_by(user_id=current_user.id).first()
    if not membership:
        flash("You must be assigned to a group before submitting work.", 'warning')
        return redirect(url_for('dashboard'))
    
    title = request.form.get('submission_title', '').strip()
    description = request.form.get('submission_description', '').strip()
    submission_type = request.form.get('submission_type', 'General')
    file = request.files.get('submission_file')
    
    if not title:
        flash("Submission title is required.", 'danger')
        return redirect(url_for('dashboard'))
    
    if not file or file.filename == '':
        flash("Please select a file to upload.", 'danger')
        return redirect(url_for('dashboard'))
    
    if not allowed_file(file.filename):
        flash(f"File type not allowed. Allowed types: {', '.join(ALLOWED_EXTENSIONS)}", 'danger')
        return redirect(url_for('dashboard'))
    
    try:
        original_filename = secure_filename(file.filename)
        # Create unique filename to avoid conflicts
        timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        stored_filename = f"{current_user.id}_{membership.group_id}_{timestamp}_{original_filename}"
        
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], stored_filename)
        file.save(filepath)
        file_size = os.path.getsize(filepath)
        file_ext = original_filename.rsplit('.', 1)[1].lower() if '.' in original_filename else ''
        
        submission = Submission(
            title=title,
            description=description,
            filename=stored_filename,
            original_filename=original_filename,
            file_size=file_size,
            file_type=file_ext,
            submission_type=submission_type,
            student_id=current_user.id,
            group_id=membership.group_id
        )
        db.session.add(submission)
        db.session.commit()
        
        flash(f"'{title}' submitted successfully!", 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Error uploading file: {str(e)}", 'danger')
    
    return redirect(url_for('dashboard'))


@app.route('/submission/download/<int:submission_id>')
@login_required
def download_submission(submission_id):
    submission = Submission.query.get_or_404(submission_id)
    
    # Access control: student (own group), supervisor (own groups), cordinator/teacher, admin
    if current_user.role == 'student':
        membership = GroupMember.query.filter_by(user_id=current_user.id, group_id=submission.group_id).first()
        if not membership:
            flash("Access denied.", 'danger')
            return redirect(url_for('dashboard'))
    elif current_user.role == 'supervisor':
        group = StudentGroup.query.get(submission.group_id)
        if not group or group.supervisor_id != current_user.id:
            flash("Access denied.", 'danger')
            return redirect(url_for('dashboard'))
    elif current_user.role not in ('cordinator', 'teacher', 'admin'):
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))
    
    return send_from_directory(
        app.config['UPLOAD_FOLDER'],
        submission.filename,
        as_attachment=True,
        download_name=submission.original_filename
    )


@app.route('/student/delete_submission/<int:submission_id>', methods=['POST'])
@login_required
def delete_submission(submission_id):
    if current_user.role != 'student':
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))
    
    submission = Submission.query.get_or_404(submission_id)
    
    if submission.student_id != current_user.id:
        flash("You can only delete your own submissions.", 'danger')
        return redirect(url_for('dashboard'))
    
    if submission.status in ('Approved', 'Reviewed'):
        flash("Cannot delete a submission that has already been reviewed.", 'warning')
        return redirect(url_for('dashboard'))
    
    try:
        # Delete the file from disk
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], submission.filename)
        if os.path.exists(filepath):
            os.remove(filepath)
        
        db.session.delete(submission)
        db.session.commit()
        flash("Submission deleted successfully.", 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Error deleting submission: {str(e)}", 'danger')
    
    return redirect(url_for('dashboard'))


@app.route('/submission/review/<int:submission_id>', methods=['POST'])
@login_required
def review_submission(submission_id):
    if current_user.role not in ('supervisor', 'cordinator', 'teacher', 'admin'):
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))
    
    submission = Submission.query.get_or_404(submission_id)
    
    # Supervisor can only review their own groups' submissions
    if current_user.role == 'supervisor':
        group = StudentGroup.query.get(submission.group_id)
        if not group or group.supervisor_id != current_user.id:
            flash("You can only review submissions from your own groups.", 'danger')
            return redirect(url_for('dashboard'))
    
    new_status = request.form.get('status', 'Reviewed')
    has_feedback_field = 'feedback' in request.form
    feedback = request.form.get('feedback', '').strip()
    
    if new_status not in ('Reviewed', 'Approved', 'Rejected'):
        flash("Invalid status.", 'danger')
        return redirect(url_for('dashboard') + '#submissions')
    
    try:
        submission.status = new_status
        if has_feedback_field:
            submission.feedback = feedback
        db.session.commit()

        try:
            group = StudentGroup.query.get(submission.group_id)
            payload = {
                'submission_id': submission.id,
                'group_id': submission.group_id,
                'status': submission.status,
                'feedback': submission.feedback,
                'title': submission.title,
                'timestamp': submission.updated_at.isoformat() if submission.updated_at else None
            }
            if group:
                group_members = GroupMember.query.filter_by(group_id=group.id).all()
                for member in group_members:
                    socketio.emit('submission_updated', payload, room=f"user_{member.user_id}")
                if group.supervisor_id:
                    socketio.emit('submission_updated', payload, room=f"user_{group.supervisor_id}")
        except Exception as emit_error:
            logger.error(f"Error emitting submission_updated event: {emit_error}")

        flash(f"Submission marked as '{new_status}'.", 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Error updating submission: {str(e)}", 'danger')
    
    return redirect(url_for('dashboard') + '#submissions')

# ========== PROJECT PROPOSAL ROUTES ==========

@app.route('/project-proposal')
@role_required('student')
def project_proposal():
    """Students in a group can view their group's project proposals (leaders can submit)."""
    group_membership = GroupMember.query.filter_by(user_id=current_user.id).first()
    if not group_membership:
        return jsonify({'success': False, 'proposals': [], 'message': 'Not assigned to a group.'}), 403
    
    student_group = StudentGroup.query.get(group_membership.group_id)
    if not student_group:
        return jsonify({'success': False, 'proposals': [], 'message': 'Group not found.'}), 404
    
    proposals = ProjectProposal.query.filter_by(
        group_id=student_group.id
    ).order_by(ProjectProposal.created_at.desc()).all()
    
    return jsonify({
        'success': True,
        'is_leader': bool(group_membership.is_leader),
        'proposals': [
            {
                'id': p.id,
                'title': p.title,
                'description': p.description,
                'major': p.major,
                'status': p.status,
                'created_at': p.created_at.strftime('%b %d, %Y at %H:%M') if p.created_at else '',
                'updated_at': p.updated_at.strftime('%b %d, %Y at %H:%M') if p.updated_at else None,
                'feedback': p.feedback,
                'file_attachment': p.file_attachment,
                'coordinator_feedback': p.feedback if p.status in ['Approved', 'Rejected'] else None
            }
            for p in proposals
        ]
    })

@app.route('/submit-project-proposal', methods=['POST'])
@role_required('student')
def submit_project_proposal():
    """Submit a new project proposal."""
    group_membership = GroupMember.query.filter_by(user_id=current_user.id).first()
    if not group_membership or not group_membership.is_leader:
        flash("Access denied. Only group leaders can submit proposals.", 'danger')
        return redirect(url_for('dashboard_student') + '#project-proposal')
    
    student_group = StudentGroup.query.get(group_membership.group_id)
    if not student_group:
        flash("Group not found.", 'danger')
        return redirect(url_for('dashboard_student') + '#project-proposal')
    
    title = request.form.get('title', '').strip()
    description = request.form.get('description', '').strip()
    major = request.form.get('major', '').strip()
    file = request.files.get('file')
    
    if not title or not description or not major:
        flash("Title, description, and category are required.", 'danger')
        return redirect(url_for('dashboard_student') + '#project-proposal')
    
    # Case-insensitive department match for coordinator (cordinator or teacher)
    coordinator = None
    if current_user.department:
        dept_l = current_user.department.strip().lower()
        for c in User.query.filter(User.role.in_(['cordinator', 'teacher'])).all():
            if c.department and c.department.strip().lower() == dept_l:
                coordinator = c
                break
    if not coordinator:
        coordinator = User.query.filter(User.role.in_(['cordinator', 'teacher'])).first()
    
    file_attachment = None
    if file and file.filename:
        if not allowed_file(file.filename):
            flash(f'Invalid file type. Allowed: {", ".join(ALLOWED_EXTENSIONS)}', 'danger')
            return redirect(url_for('dashboard_student') + '#project-proposal')
        
        proposals_dir = os.path.join(app.config['UPLOAD_FOLDER'], 'proposals')
        os.makedirs(proposals_dir, exist_ok=True)
        
        original_filename = file.filename
        timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        stored_filename = f"proposal_{group_membership.group_id}_{timestamp}_{secure_filename(original_filename)}"
        
        filepath = os.path.join(proposals_dir, stored_filename)
        file.save(filepath)
        file_attachment = f"proposals/{stored_filename}"
    
    try:
        proposal = ProjectProposal(
            title=title,
            description=description,
            major=major,
            student_id=current_user.id,
            group_id=student_group.id,
            supervisor_id=student_group.supervisor_id,
            coordinator_id=coordinator.id if coordinator else None,
            status='Pending',
            file_attachment=file_attachment
        )
        db.session.add(proposal)
        db.session.commit()
        flash("Project proposal submitted successfully! Awaiting coordinator approval.", 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Error submitting proposal: {str(e)}", 'danger')
    
    return redirect(url_for('dashboard_student') + '#project-proposal')

@app.route('/proposal/<int:proposal_id>/download')
@login_required
def download_proposal_file(proposal_id):
    """Download attached proposal file (group member, assigned supervisor, coordinator, or admin)."""
    proposal = ProjectProposal.query.get_or_404(proposal_id)
    
    is_allowed = (
        current_user.id == proposal.student_id
        or current_user.role in ('cordinator', 'teacher', 'admin')
    )
    if not is_allowed and proposal.group_id:
        grp = StudentGroup.query.get(proposal.group_id)
        if grp and current_user.role == 'supervisor' and grp.supervisor_id == current_user.id:
            is_allowed = True
        elif current_user.role == 'student':
            if GroupMember.query.filter_by(group_id=proposal.group_id, user_id=current_user.id).first():
                is_allowed = True

    if not is_allowed:
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))
    
    if not proposal.file_attachment:
        flash("No file attached to this proposal.", 'danger')
        return redirect(url_for('dashboard'))
    
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], proposal.file_attachment)
    if not os.path.exists(filepath):
        flash("File not found.", 'danger')
        return redirect(url_for('dashboard'))
    
    return send_from_directory(
        os.path.dirname(filepath),
        os.path.basename(filepath),
        as_attachment=True
    )

@app.route('/proposal/<int:proposal_id>/approve', methods=['POST'])
@login_required
def approve_proposal(proposal_id):
    """Coordinator approves a project proposal and syncs project title/details onto the group."""
    if current_user.role not in ('cordinator', 'teacher', 'admin'):
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))
    proposal = ProjectProposal.query.get_or_404(proposal_id)
    
    if current_user.role != 'admin':
        owns_proposal = (proposal.coordinator_id == current_user.id) or (
            proposal.coordinator_id is None and proposal.group and _coordinator_owns_group(proposal.group, current_user)
        )
        if not owns_proposal:
            flash("Access denied. This proposal is not for your department.", 'danger')
            return redirect(url_for('dashboard_cordinator') + '#project-proposals')
    
    feedback = request.form.get('feedback', '').strip()
    
    try:
        proposal.status = 'Approved'
        proposal.coordinator_id = proposal.coordinator_id or current_user.id
        proposal.feedback = feedback if feedback else "Your proposal has been approved!"
        proposal.updated_at = datetime.datetime.utcnow()

        # Sync approved proposal title & description onto StudentGroup & ProjectDetails
        if proposal.group_id:
            grp = StudentGroup.query.get(proposal.group_id)
            if grp:
                grp.project_title = proposal.title
                grp.project_description = proposal.description
                details = ProjectDetails.query.filter_by(group_id=grp.id).first()
                if not details:
                    db.session.add(ProjectDetails(
                        group_id=grp.id,
                        description=proposal.description,
                        major=proposal.major,
                        progress=10
                    ))
                else:
                    details.description = proposal.description
                    details.major = proposal.major

        notification_msg = f"Your project proposal '{proposal.title}' has been approved!"
        db.session.add(Notification(
            user_id=proposal.student_id,
            message=notification_msg,
            notification_type='proposal_approved',
            is_read=False
        ))
        db.session.commit()
        flash(f"Proposal '{proposal.title}' approved and synced to the group!", 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Error approving proposal: {str(e)}", 'danger')
    
    return redirect(url_for('dashboard_cordinator') + '#project-proposals')

@app.route('/proposal/<int:proposal_id>/reject', methods=['POST'])
@login_required
def reject_proposal(proposal_id):
    """Coordinator rejects a project proposal."""
    if current_user.role not in ('cordinator', 'teacher', 'admin'):
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))
    proposal = ProjectProposal.query.get_or_404(proposal_id)
    
    if current_user.role != 'admin':
        owns_proposal = (proposal.coordinator_id == current_user.id) or (
            proposal.coordinator_id is None and proposal.group and _coordinator_owns_group(proposal.group, current_user)
        )
        if not owns_proposal:
            flash("Access denied. This proposal is not for your department.", 'danger')
            return redirect(url_for('dashboard_cordinator') + '#project-proposals')
    
    feedback = request.form.get('feedback', '').strip()
    if not feedback:
        flash("Please provide a reason for rejection.", 'danger')
        return redirect(url_for('dashboard_cordinator') + '#project-proposals')
    
    try:
        proposal.status = 'Rejected'
        proposal.coordinator_id = proposal.coordinator_id or current_user.id
        proposal.feedback = feedback
        proposal.updated_at = datetime.datetime.utcnow()

        notification_msg = f"Your project proposal '{proposal.title}' was rejected. Reason: {feedback[:100]}"
        db.session.add(Notification(
            user_id=proposal.student_id,
            message=notification_msg,
            notification_type='proposal_rejected',
            is_read=False
        ))
        db.session.commit()
        flash(f"Proposal '{proposal.title}' rejected.", 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Error rejecting proposal: {str(e)}", 'danger')
    
    return redirect(url_for('dashboard_cordinator') + '#project-proposals')

# ========== ASSIGN WORK ROUTES ==========

@app.route('/supervisor/assign_work', methods=['POST'])
@login_required
def assign_work():
    if current_user.role != 'supervisor':
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))

    group_id = request.form.get('work_group_id', type=int)
    title = request.form.get('work_title', '').strip()
    description = request.form.get('work_description', '').strip()
    due_date_str = request.form.get('work_due_date', '').strip()
    due_time_str = request.form.get('work_due_time', '').strip()
    priority = request.form.get('work_priority', 'Medium')
    work_type = request.form.get('work_type', 'General')
    assigned_to_val = request.form.get('work_assigned_to', '').strip()  # '' = whole group, or user_id

    if not group_id or not title:
        flash("Group and title are required.", 'danger')
        return redirect(url_for('dashboard'))

    # Verify supervisor owns this group
    group = StudentGroup.query.get(group_id)
    if not group or group.supervisor_id != current_user.id:
        flash("You can only assign work to your own groups.", 'danger')
        return redirect(url_for('dashboard'))

    due_date = None
    due_time = None
    if due_date_str:
        try:
            due_date = datetime.datetime.strptime(due_date_str, '%Y-%m-%d').date()
        except ValueError:
            flash("Invalid date format.", 'danger')
            return redirect(url_for('dashboard'))
    if due_time_str:
        try:
            due_time = datetime.datetime.strptime(due_time_str, '%H:%M').strftime('%H:%M')
        except ValueError:
            flash("Invalid time format.", 'danger')
            return redirect(url_for('dashboard'))

    file_attachment = None
    work_file = request.files.get('work_attachment')
    if work_file and work_file.filename:
        if allowed_file(work_file.filename):
            filename = secure_filename(work_file.filename)
            stored_filename = f"assigned_{group_id}_{int(datetime.datetime.utcnow().timestamp())}_{secrets.token_hex(6)}_{filename}"
            work_file.save(os.path.join(app.config['UPLOAD_FOLDER'], stored_filename))
            file_attachment = stored_filename
        else:
            flash("Invalid file type. Allowed file types: PDF, DOC, DOCX, PPT, PPTX, XLS, XLSX, TXT, ZIP, RAR, PNG, JPG, JPEG.", 'danger')
            return redirect(url_for('dashboard'))

    assigned_to_id = None
    if assigned_to_val:
        assigned_to_id = int(assigned_to_val)
        # Verify the student is actually in the group
        member = GroupMember.query.filter_by(user_id=assigned_to_id, group_id=group_id).first()
        if not member:
            flash("Selected student is not in this group.", 'danger')
            return redirect(url_for('dashboard'))

    if priority not in ('Low', 'Medium', 'High', 'Urgent'):
        priority = 'Medium'

    try:
        work = AssignedWork(
            title=title,
            description=description,
            due_date=due_date,
            due_time=due_time,
            file_attachment=file_attachment,
            priority=priority,
            work_type=work_type,
            group_id=group_id,
            assigned_to=assigned_to_id,
            assigned_by=current_user.id
        )
        db.session.add(work)
        db.session.commit()

        try:
            payload = {
                'work_id': work.id,
                'title': work.title,
                'description': work.description,
                'due_date': work.due_date.isoformat() if work.due_date else None,
                'due_time': work.due_time,
                'priority': work.priority,
                'work_type': work.work_type,
                'group_id': work.group_id,
                'assigned_to': work.assigned_to,
                'assigned_by': work.assigned_by,
                'timestamp': work.created_at.isoformat() if work.created_at else None
            }

            group_members = GroupMember.query.filter_by(group_id=group_id).all()
            for member in group_members:
                socketio.emit('task_updated', payload, room=f"user_{member.user_id}")
            if group.supervisor_id:
                socketio.emit('task_updated', payload, room=f"user_{group.supervisor_id}")
        except Exception as emit_error:
            logger.error(f"Error emitting task_updated event: {emit_error}")

        student_name = "Entire Group"
        if assigned_to_id:
            student = User.query.get(assigned_to_id)
            student_name = f"{student.first_name} {student.last_name}" if student else "Student"

        flash(f"Work '{title}' assigned to {student_name} successfully!", 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Error assigning work: {str(e)}", 'danger')

    return redirect(url_for('dashboard'))


@app.route('/supervisor/download_assigned_work/<int:work_id>', methods=['GET'])
@login_required
def download_assigned_work(work_id):
    work = AssignedWork.query.get_or_404(work_id)
    if not work.file_attachment:
        flash("No attachment available for this work item.", 'warning')
        return redirect(url_for('dashboard'))

    if current_user.role == 'supervisor':
        if work.assigned_by != current_user.id:
            flash("Access denied.", 'danger')
            return redirect(url_for('dashboard'))
    elif current_user.role == 'student':
        membership = GroupMember.query.filter_by(user_id=current_user.id, group_id=work.group_id).first()
        if not membership or (work.assigned_to and work.assigned_to != current_user.id):
            flash("Access denied.", 'danger')
            return redirect(url_for('dashboard'))
    else:
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))

    return send_from_directory(app.config['UPLOAD_FOLDER'], work.file_attachment, as_attachment=True, download_name=work.file_attachment)


@app.route('/supervisor/edit_work/<int:work_id>', methods=['POST'])
@login_required
def edit_assigned_work(work_id):
    if current_user.role != 'supervisor':
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))

    work = AssignedWork.query.get_or_404(work_id)
    group = StudentGroup.query.get(work.group_id)
    if not group or group.supervisor_id != current_user.id:
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))

    new_status = request.form.get('edit_work_status', '').strip()
    new_title = request.form.get('edit_work_title', '').strip()
    new_description = request.form.get('edit_work_description', '').strip()
    new_due_date_str = request.form.get('edit_work_due_date', '').strip()
    new_due_time_str = request.form.get('edit_work_due_time', '').strip()
    new_priority = request.form.get('edit_work_priority', '').strip()

    try:
        if new_title:
            work.title = new_title
        if new_description is not None:
            work.description = new_description
        if new_status and new_status in ('Pending', 'In Progress', 'Submitted', 'Completed', 'Overdue', 'Needs Revision'):
            work.status = new_status
        if new_priority and new_priority in ('Low', 'Medium', 'High', 'Urgent'):
            work.priority = new_priority
        if new_due_date_str:
            work.due_date = datetime.datetime.strptime(new_due_date_str, '%Y-%m-%d').date()
        if new_due_time_str:
            work.due_time = datetime.datetime.strptime(new_due_time_str, '%H:%M').strftime('%H:%M')
        else:
            work.due_time = None

        db.session.commit()
        flash(f"Work '{work.title}' updated.", 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Error updating work: {str(e)}", 'danger')

    return redirect(url_for('dashboard'))


@app.route('/supervisor/delete_work/<int:work_id>', methods=['POST'])
@login_required
def delete_assigned_work(work_id):
    if current_user.role != 'supervisor':
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))

    work = AssignedWork.query.get_or_404(work_id)
    group = StudentGroup.query.get(work.group_id)
    if not group or group.supervisor_id != current_user.id:
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))

    try:
        title = work.title
        db.session.delete(work)
        db.session.commit()
        flash(f"Work '{title}' deleted.", 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Error deleting work: {str(e)}", 'danger')

    return redirect(url_for('dashboard'))


@app.route('/student/update_work/<int:work_id>', methods=['POST'])
@login_required
def student_update_work(work_id):
    if current_user.role != 'student':
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))

    work = AssignedWork.query.get_or_404(work_id)

    # Verify: student must be in the group AND either assigned_to is this student or the whole group
    membership = GroupMember.query.filter_by(user_id=current_user.id, group_id=work.group_id).first()
    if not membership:
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))
    if work.assigned_to and work.assigned_to != current_user.id:
        flash("This work is not assigned to you.", 'danger')
        return redirect(url_for('dashboard'))

    new_status = request.form.get('student_work_status', '').strip()
    response_text = request.form.get('student_work_response', '').strip()
    submission_file = request.files.get('student_submission_file')

    if new_status not in ('In Progress', 'Submitted'):
        flash("Invalid status update.", 'danger')
        return redirect(url_for('dashboard'))

    try:
        if submission_file and submission_file.filename:
            if not allowed_file(submission_file.filename):
                flash(f"File type not allowed. Allowed types: {', '.join(ALLOWED_EXTENSIONS)}", 'danger')
                return redirect(url_for('dashboard'))

            original_filename = secure_filename(submission_file.filename)
            timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
            stored_filename = f"submission_{current_user.id}_{work.id}_{timestamp}_{original_filename}"
            filepath = os.path.join(app.config['UPLOAD_FOLDER'], stored_filename)
            submission_file.save(filepath)
            file_size = os.path.getsize(filepath)
            file_ext = original_filename.rsplit('.', 1)[1].lower() if '.' in original_filename else ''

            submission = Submission(
                title=work.title,
                description=response_text or f"Submission for '{work.title}'",
                filename=stored_filename,
                original_filename=original_filename,
                file_size=file_size,
                file_type=file_ext,
                submission_type='Task Submission',
                student_id=current_user.id,
                group_id=work.group_id,
                status='Submitted'
            )
            db.session.add(submission)
            db.session.flush()
            work.submission_id = submission.id

        work.status = new_status
        if response_text:
            work.student_response = response_text
        db.session.commit()
        flash(f"Work '{work.title}' marked as '{new_status}'.", 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Error updating work: {str(e)}", 'danger')

    return redirect(url_for('dashboard'))


@app.route('/supervisor/review_work/<int:work_id>', methods=['POST'])
@login_required
def supervisor_review_work(work_id):
    if current_user.role != 'supervisor':
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))

    work = AssignedWork.query.get_or_404(work_id)
    group = StudentGroup.query.get(work.group_id)
    if not group or group.supervisor_id != current_user.id:
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))

    action = request.form.get('review_action', '').strip()
    comment = request.form.get('supervisor_comment', '').strip()

    try:
        if action == 'approve':
            work.status = 'Completed'
            flash_msg = f"Work '{work.title}' approved and marked as completed."
        elif action == 'needs_revision':
            work.status = 'Needs Revision'
            flash_msg = f"Work '{work.title}' sent back for revision."
        elif action == 'reject':
            work.status = 'Pending'
            flash_msg = f"Work '{work.title}' rejected and reset to Pending."
        else:
            flash("Invalid review action.", 'danger')
            return redirect(url_for('dashboard'))

        if comment:
            work.supervisor_comment = comment

        db.session.commit()
        logger.info(f"Supervisor {current_user.email} reviewed work '{work.title}': {action}")
        flash(flash_msg, 'success')
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error reviewing work: {str(e)}")
        flash(f"Error: {str(e)}", 'danger')

    return redirect(url_for('dashboard'))


# ========== EVALUATION ROUTES ==========

@app.route('/supervisor/update_progress', methods=['POST'])
@login_required
def supervisor_update_progress():
    if current_user.role != 'supervisor':
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))
    
    group_id = request.form.get('group_id')
    progress = request.form.get('progress', 0, type=int)
    
    try:
        group = StudentGroup.query.get(group_id)
        if not group or group.supervisor_id != current_user.id:
            flash("Invalid group or access denied.", 'danger')
            return redirect(url_for('dashboard'))
        
        progress = max(0, min(100, progress))
        
        details = ProjectDetails.query.filter_by(group_id=group.id).first()
        if not details:
            details = ProjectDetails(group_id=group.id, progress=progress)
            db.session.add(details)
        else:
            details.progress = progress
        
        db.session.commit()
        flash(f"Progress for {group.group_id} updated to {progress}%.", 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Error: {str(e)}", 'danger')
    
    return redirect(url_for('dashboard_supervisor') + '#all-groups')

@app.route('/supervisor/evaluate_group', methods=['POST'])
@login_required
def supervisor_evaluate_group():
    if current_user.role != 'supervisor':
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))
    
    group_id = request.form.get('group_id')
    status = request.form.get('status', 'Pending')
    feedback = request.form.get('feedback', '').strip()
    student_feedback = request.form.get('student_feedback', '').strip()

    # Capture optional rubric marks and include formatted summary in feedback so nothing is discarded
    rubric_fields = [
        ('Problem Definition', 'marks_problem_definition', 10),
        ('Methodology', 'marks_methodology', 20),
        ('System Design', 'marks_system_design', 20),
        ('Implementation', 'marks_implementation', 25),
        ('Testing', 'marks_testing', 15),
        ('Documentation', 'marks_documentation', 10),
    ]
    rubric_parts = []
    rubric_total = 0.0
    for label, field, max_val in rubric_fields:
        raw = request.form.get(field, '').strip()
        if raw != '':
            try:
                val = max(0.0, min(float(max_val), float(raw)))
                rubric_total += val
                rubric_parts.append(f"{label}: {val:g}/{max_val}")
            except ValueError:
                pass
    if rubric_parts:
        rubric_summary = f"[Rubric Total: {rubric_total:g}/100 — " + ", ".join(rubric_parts) + "]"
        feedback = f"{rubric_summary}\n{feedback}".strip() if feedback else rubric_summary
    
    try:
        group = StudentGroup.query.get(group_id)
        if not group or group.supervisor_id != current_user.id:
            flash("Invalid group or access denied.", 'danger')
            return redirect(url_for('dashboard_supervisor') + '#evaluations')
        
        if status not in ('Pending', 'Accepted', 'Conditionally Accepted', 'Deferred', 'Completed'):
            flash("Invalid evaluation status.", 'danger')
            return redirect(url_for('dashboard_supervisor') + '#evaluations')
        
        project_status = ProjectStatus.query.filter_by(group_id=group.id, teacher_id=current_user.id).first()
        if not project_status:
            project_status = ProjectStatus(
                group_id=group.id,
                teacher_id=current_user.id,
                status=status,
                feedback=feedback,
                student_feedback=student_feedback
            )
            db.session.add(project_status)
        else:
            project_status.status = status
            project_status.feedback = feedback
            project_status.student_feedback = student_feedback
        
        db.session.commit()
        flash(f"Group {group.group_id} evaluated as '{status}'.", 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Error: {str(e)}", 'danger')
    
    return redirect(url_for('dashboard_supervisor') + '#evaluations')

@app.route('/seed_data')
def seed_data():
    # Only run this in development
    if app.config['ENV'] != 'production':
        # Create sample student groups for the current user
        if current_user.is_authenticated and current_user.role == 'teacher':
            # Check if groups already exist
            existing_groups = StudentGroup.query.filter_by(supervisor_id=current_user.id).all()
            if not existing_groups:
                groups = [
                    StudentGroup(group_id="G23", project_title="Smart Healthcare Monitoring System", supervisor_id=current_user.id),
                    StudentGroup(group_id="G17", project_title="Cloud-based Inventory System", supervisor_id=current_user.id),
                    StudentGroup(group_id="G19", project_title="Machine Learning for Financial Analysis", supervisor_id=current_user.id),
                    StudentGroup(group_id="G21", project_title="E-commerce Recommendation Engine", supervisor_id=current_user.id),
                    StudentGroup(group_id="G24", project_title="Blockchain for Supply Chain Tracking", supervisor_id=current_user.id),
                    StudentGroup(group_id="G27", project_title="Social Media Sentiment Analysis", supervisor_id=current_user.id),
                    StudentGroup(group_id="G29", project_title="Virtual Reality Campus Tour", supervisor_id=current_user.id)
                ]
                db.session.add_all(groups)
                db.session.commit()
                
                # Add sample remarks
                group1 = StudentGroup.query.filter_by(group_id="G23").first()
                group2 = StudentGroup.query.filter_by(group_id="G17").first()
                
                remarks = [
                    Remark(content="The team is making excellent progress with their data collection module.", 
                           teacher_id=current_user.id, group_id=group1.id),
                    Remark(content="Need to improve API documentation and integration testing.", 
                           teacher_id=current_user.id, group_id=group2.id),
                    Remark(content="Weekly progress reports are well-structured. Keep up the good work!", 
                           teacher_id=current_user.id, group_id=group1.id)
                ]
                db.session.add_all(remarks)
                db.session.commit()
                
                flash("Sample data created successfully!")
            else:
                flash("Sample data already exists!")
        else:
            flash("You need to be logged in as a teacher to create sample data.")
        return redirect(url_for('dashboard'))
    flash("This operation is not permitted in production.")
    return redirect(url_for('index'))

@app.route('/login/google')
def login_google():
    if not google or not OAUTH_CONFIGURED:
        flash('Google OAuth is not configured. Please set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in your .env file.', 'warning')
        return redirect(url_for('login'))
    
    # Require role selection before Google login (Administrator OAuth is disabled)
    selected_role = request.args.get('role', '').strip().lower()
    if selected_role == 'admin':
        flash('Administrator accounts must sign in with email and password.', 'danger')
        return redirect(url_for('login'))
    if not selected_role or selected_role not in ('student', 'cordinator', 'teacher', 'supervisor'):
        flash('Please select your role before signing in with Google.', 'warning')
        return redirect(url_for('login'))
    
    # Store selected role in session for use after OAuth callback
    session['google_login_role'] = selected_role
    
    try:
        # Use localhost instead of 127.0.0.1 for Google OAuth compatibility
        redirect_uri = url_for('authorize', _external=True).replace('127.0.0.1', 'localhost')
        return google.authorize_redirect(redirect_uri)
    except Exception as e:
        flash(f'Google authentication error: {str(e)}. Please try again or use regular login.', 'danger')
        return redirect(url_for('login'))

@app.route('/authorize')
def authorize():
    if not google or not OAUTH_CONFIGURED:
        flash('Google OAuth is not properly configured.', 'warning')
        return redirect(url_for('login'))
    
    try:
        token = google.authorize_access_token()
        user_info = token.get('userinfo')
        
        if not user_info:
            flash('Failed to retrieve user information from Google. Please try again.', 'danger')
            return redirect(url_for('login'))
        
        # Get the role that was selected before Google login
        selected_role = (session.pop('google_login_role', None) or '').strip().lower()
        if not selected_role or selected_role == 'admin':
            flash('Administrator accounts must sign in with email and password.', 'danger')
            return redirect(url_for('login'))

        google_email = (user_info.get('email') or '').strip().lower()

        # Check if user exists with the given Google ID
        user = User.query.filter_by(google_id=user_info['sub']).first()

        if not user:
            # Check if a pre-registered user exists with the same email
            user = User.query.filter(db.func.lower(User.email) == google_email).first()

            if user:
                if user.role == 'admin':
                    flash('Administrator accounts must sign in with email and password.', 'danger')
                    return redirect(url_for('login'))
                # Verify the selected role matches the existing user's role
                user_role_normalized = 'cordinator' if user.role == 'teacher' else user.role
                selected_role_normalized = 'cordinator' if selected_role == 'teacher' else selected_role

                if user_role_normalized != selected_role_normalized:
                    flash(f'Invalid role selected. You are registered as a {user.role}.', 'danger')
                    return redirect(url_for('login'))

                # Associate Google ID with the existing account
                user.google_id = user_info['sub']
                db.session.commit()
            else:
                # Never auto-create unauthorized accounts via OAuth
                flash('No registered account found for this Google email. Please contact your administrator.', 'danger')
                return redirect(url_for('login'))
        else:
            if user.role == 'admin':
                flash('Administrator accounts must sign in with email and password.', 'danger')
                return redirect(url_for('login'))
            # Existing Google-linked user — verify role matches
            user_role_normalized = 'cordinator' if user.role == 'teacher' else user.role
            selected_role_normalized = 'cordinator' if selected_role == 'teacher' else selected_role

            if user_role_normalized != selected_role_normalized:
                flash(f'Invalid role selected. You are registered as a {user.role}.', 'danger')
                return redirect(url_for('login'))
        
        # Issue an isolated per-tab Bearer JWT instead of setting a shared auth cookie
        tab_token, _ = create_tab_session_token(
            user,
            remember=False,
            ip_address=request.remote_addr,
            user_agent=request.headers.get('User-Agent', 'Unknown')[:255],
        )
        return render_template(
            'tab_oauth_callback.html',
            auth_token=tab_token,
            auth_user=_serialize_auth_user(user),
            redirect_url=_get_role_dashboard_url(user),
        )
    except Exception as e:
        flash(f'Google login failed: {str(e)}. Please use regular login.', 'danger')
        return redirect(url_for('login'))

@app.route('/forgot-password', methods=['GET', 'POST'])
@rate_limit('3 per minute')
def forgot_password():
    if request.method == 'POST':
        email = request.form.get('email')
        user = User.query.filter_by(email=email).first()
        
        if user:
            # Generate a token
            token = user.generate_reset_token()
            
            # Create the reset link
            reset_link = url_for('reset_password', token=token, email=email, _external=True)
            
            # Create the email message
            subject = "Password Reset Request"
            body = f"""
To reset your password, visit the following link:
{reset_link}

If you did not make this request, simply ignore this email and no changes will be made.
"""
            # Send the email using our reliable function
            success, message = send_email(email, subject, body)
            
            if success:
                # Show a detailed message regardless of whether we're in debug mode
                # This makes it clearer for the user what they need to do
                if "saved to file" in message:
                    file_path = message.split(": ")[1]
                    flash(f'Due to email restrictions, your reset link has been saved locally instead of being sent. Please check this file for your reset link: {file_path}', 'warning')
                    flash(f'Reset link: <a href="{reset_link}">{reset_link}</a>', 'info')
                    return render_template('forgot_password.html')
                else:
                    flash(f'A password reset link has been sent to your email {email}. Please check your inbox (and spam folder).', 'success')
                    # Still provide the direct link in development mode
                    if app.debug:
                        flash(f'For testing purposes, you can also use this direct link: <a href="{reset_link}">{reset_link}</a>', 'info')
                        return render_template('forgot_password.html')
                    return redirect(url_for('login'))
            else:
                # Show error message if email sending failed
                flash(f'Error sending email: {message}', 'danger')
                # Always provide the reset link in development mode for testing
                if app.debug:
                    flash(f'Reset link: <a href="{reset_link}">{reset_link}</a>', 'info')
                
                return render_template('forgot_password.html')
        else:
            flash('No account found with that email address.', 'danger')
    
    return render_template('forgot_password.html')

@app.route('/reset-password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    email = request.args.get('email')
    user = User.query.filter_by(email=email).first()
    
    if not user or not user.verify_reset_token(token):
        flash('Invalid or expired reset token.', 'danger')
        return redirect(url_for('forgot_password'))
    
    if request.method == 'POST':
        password = request.form.get('password')
        confirm_password = request.form.get('confirm_password')
        
        if password != confirm_password:
            flash('Passwords do not match.', 'danger')
            return render_template('reset_password.html', token=token, email=email)
        
        user.set_password(password)
        user.clear_reset_token()
        db.session.commit()
        
        flash('Your password has been updated! You can now log in with your new password.', 'success')
        return redirect(url_for('login'))
    
    return render_template('reset_password.html', token=token, email=email)

@app.route('/email-instructions')
def email_instructions():
    """Show instructions on how to find and use password reset emails in development mode."""
    return render_template('email_instructions.html')

# Admin User Management
@app.route('/admin/users')
@login_required
def admin_users():
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    # User management is in the admin dashboard (dashboard_admin_modern) #users section
    return redirect(url_for('dashboard_admin') + '#users')

@app.route('/admin/add_user', methods=['POST'])
@login_required
def admin_add_user():
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    email = (request.form.get('email') or '').strip().lower()
    first_name = (request.form.get('firstName') or '').strip()
    last_name = (request.form.get('lastName') or '').strip()
    role = (request.form.get('role') or '').strip().lower()
    if role == 'teacher':
        role = 'cordinator'
    password = request.form.get('password') or ''

    # Role-specific profile fields
    department = (request.form.get('department') or '').strip()
    program = (request.form.get('program') or '').strip()
    semester = (request.form.get('semester') or '').strip()
    section = (request.form.get('section') or '').strip()
    batch = (request.form.get('batch') or '').strip()

    emp_id = (request.form.get('emp_id') or '').strip()
    highest_degree = (request.form.get('highest_degree') or '').strip()
    specialization = (request.form.get('specialization') or '').strip()

    def redirect_with_prefill(message, category='danger'):
        flash(message, category)
        return redirect(url_for('dashboard_admin') + '#users')

    if role not in ('student', 'supervisor', 'cordinator', 'admin'):
        return redirect_with_prefill('Please select a valid role')

    if not email or not first_name or not last_name or not password:
        return redirect_with_prefill('Please fill all required basic fields')

    if len(password) < 8:
        return redirect_with_prefill('Password must be at least 8 characters long')

    if role == 'student':
        if not all([department, program, semester, section, batch]):
            return redirect_with_prefill('For student account, department, program, semester, section and batch are required')

    if role in ('supervisor', 'cordinator'):
        if not department or not highest_degree:
            return redirect_with_prefill(f'For {role} account, teaching department and highest degree are required')

    # Prevent more than two coordinators in the same department
    if role == 'cordinator':
        existing_coordinator_count = User.query.filter_by(role='cordinator', department=department).count()
        if existing_coordinator_count >= 2:
            return redirect_with_prefill(f'A maximum of two coordinators are allowed for the {department} department')
    
    # Check if user already exists
    if User.query.filter_by(email=email).first():
        return redirect_with_prefill('Email already registered')
    
    # Create new user
    user = User(
        email=email,
        first_name=first_name,
        last_name=last_name,
        role=role,
        department=department or None,
        program=program or None,
        semester=semester or None,
        section=section or None,
        batch=batch or None,
        emp_id=emp_id or None,
        highest_degree=highest_degree or None,
        specialization=specialization or None
    )
    user.set_password(password)
    
    db.session.add(user)
    db.session.commit()
    
    flash(f'User {first_name} {last_name} added successfully', 'success')
    return redirect(url_for('dashboard') + '#users')

@app.route('/admin/create_user', methods=['POST'])
@login_required
def admin_create_user():
    return admin_add_user()

@app.route('/admin/edit_user/<int:user_id>', methods=['POST'])
@login_required
def admin_edit_user(user_id):
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    user = User.query.get_or_404(user_id)
    
    try:
        new_email = request.form.get('email')
        # Check for duplicate email (excluding current user)
        if new_email != user.email:
            existing = User.query.filter_by(email=new_email).first()
            if existing:
                flash(f'Email {new_email} is already in use by another user', 'danger')
                return redirect(url_for('dashboard') + '#users')
        
        user.email = new_email
        user.first_name = request.form.get('firstName')
        user.last_name = request.form.get('lastName')
        user.role = request.form.get('role')
        
        # Only update password if provided
        if request.form.get('password'):
            user.set_password(request.form.get('password'))
        
        db.session.commit()
        flash(f'User {user.first_name} {user.last_name} updated successfully', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error updating user: {str(e)}', 'danger')
    return redirect(url_for('dashboard') + '#users')

@app.route('/admin/delete_user/<int:user_id>', methods=['POST'])
@login_required
def admin_delete_user(user_id):
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    user = User.query.get_or_404(user_id)

    # Keep admin on the same dashboard users view (including page/filter/search) after delete.
    next_url = (request.form.get('next') or request.referrer or '').strip()
    fallback_url = url_for('dashboard_admin') + '#users'

    def _safe_users_redirect(target):
        if not target:
            return fallback_url

        parsed = urlparse(target)

        # Prevent open redirects to external hosts.
        if parsed.netloc and parsed.netloc != request.host:
            return fallback_url

        path = parsed.path or ''
        if not path.startswith('/'):
            return fallback_url

        query = f"?{parsed.query}" if parsed.query else ''
        redirect_url = f"{path}{query}"
        if '#users' not in redirect_url:
            redirect_url = f"{redirect_url}#users"
        return redirect_url

    redirect_url = _safe_users_redirect(next_url)
    
    try:
        # Check if this user has any group memberships
        # Define inspector to check if table exists
        inspector = inspect(db.engine)
        
        # Only attempt to delete group memberships if the table exists
        if 'group_member' in inspector.get_table_names():
            # Delete any group memberships
            GroupMember.query.filter_by(user_id=user.id).delete()
        
        # Delete user remarks if they were cordinator/teacher
        if user.role in ('cordinator', 'teacher'):
            Remark.query.filter_by(teacher_id=user.id).delete()

        # Delete teaching schedules and assigned vivas first to avoid
        # validator errors that require teacher_id to stay populated.
        TeacherSchedule.query.filter_by(teacher_id=user.id).delete(synchronize_session=False)
        Viva.query.filter_by(teacher_id=user.id).delete(synchronize_session=False)
        
        # Delete ProjectStatus records where this user is the teacher/evaluator
        ProjectStatus.query.filter_by(teacher_id=user.id).delete()
        
        # Handle groups if they were a supervisor
        if user.role == 'supervisor':
            # Just set supervisor_id to NULL for any groups they supervised
            groups = StudentGroup.query.filter_by(supervisor_id=user.id).all()
            for group in groups:
                group.supervisor_id = None
        
        # Now delete the user
        db.session.delete(user)
        db.session.commit()
        
        flash(f'User {user.email} has been deleted.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error deleting user: {str(e)}', 'danger')
    
    return redirect(redirect_url)

# Admin view user profile
@app.route('/admin/view_user/<int:user_id>')
@login_required
def admin_view_user(user_id):
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    user = User.query.get_or_404(user_id)
    return render_template('admin_view_user_profile_fixed.html', user=user)

@app.route('/admin/update_user/<int:user_id>', methods=['POST'])
@login_required
def admin_update_user(user_id):
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))

    user = User.query.get_or_404(user_id)

    # Keep existing values when disabled/unsubmitted fields are absent.
    role = (request.form.get('role') or user.role or '').strip().lower()
    email = (request.form.get('email') or user.email or '').strip().lower()
    first_name = (request.form.get('first_name') or user.first_name or '').strip()
    last_name = (request.form.get('last_name') or user.last_name or '').strip()

    department = (request.form.get('department') if request.form.get('department') is not None else user.department)
    program = (request.form.get('program') if request.form.get('program') is not None else user.program)
    semester = (request.form.get('semester') if request.form.get('semester') is not None else user.semester)
    section = (request.form.get('section') if request.form.get('section') is not None else user.section)
    batch = (request.form.get('batch') if request.form.get('batch') is not None else user.batch)

    emp_id = (request.form.get('emp_id') if request.form.get('emp_id') is not None else user.emp_id)
    highest_degree = (request.form.get('highest_degree') if request.form.get('highest_degree') is not None else user.highest_degree)
    specialization = (request.form.get('specialization') if request.form.get('specialization') is not None else user.specialization)

    department = department.strip() if isinstance(department, str) else department
    program = program.strip() if isinstance(program, str) else program
    semester = semester.strip() if isinstance(semester, str) else semester
    section = section.strip() if isinstance(section, str) else section
    batch = batch.strip() if isinstance(batch, str) else batch
    emp_id = emp_id.strip() if isinstance(emp_id, str) else emp_id
    highest_degree = highest_degree.strip() if isinstance(highest_degree, str) else highest_degree
    specialization = specialization.strip() if isinstance(specialization, str) else specialization

    if role not in ('student', 'supervisor', 'cordinator', 'admin'):
        flash('Invalid role selected', 'danger')
        return redirect(url_for('admin_view_user', user_id=user.id))

    if not email or not first_name or not last_name:
        flash('Email, first name and last name are required', 'danger')
        return redirect(url_for('admin_view_user', user_id=user.id))

    if email != user.email:
        existing = User.query.filter_by(email=email).first()
        if existing and existing.id != user.id:
            flash('This email is already in use by another user', 'danger')
            return redirect(url_for('admin_view_user', user_id=user.id))

    if role == 'student':
        if not all([department, program, semester, section, batch]):
            flash('Student requires department, program, semester, section and batch', 'danger')
            return redirect(url_for('admin_view_user', user_id=user.id))
    elif role in ('supervisor', 'cordinator'):
        if not department or not highest_degree:
            flash(f'{role.title()} requires teaching department and highest degree', 'danger')
            return redirect(url_for('admin_view_user', user_id=user.id))

    try:
        user.role = role
        user.email = email
        user.first_name = first_name
        user.last_name = last_name

        user.department = department or None
        user.program = program or None
        user.semester = semester or None
        user.section = section or None
        user.batch = batch or None

        user.emp_id = emp_id or None
        user.highest_degree = highest_degree or None
        user.specialization = specialization or None

        # Clear non-applicable fields when role changes
        if role == 'student':
            user.emp_id = None if not user.emp_id else user.emp_id
            user.highest_degree = None
            user.specialization = None
        elif role in ('supervisor', 'cordinator'):
            user.program = None
            user.semester = None
            user.section = None
            user.batch = None

        db.session.commit()
        flash('User information updated successfully', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error updating user information: {str(e)}', 'danger')

    return redirect(url_for('admin_view_user', user_id=user.id))

# Admin reset user password
@app.route('/admin/reset_user_password/<int:user_id>', methods=['POST'])
@login_required
def admin_reset_user_password(user_id):
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    user = User.query.get_or_404(user_id)
    new_password = request.form.get('new_password')
    confirm_password = request.form.get('confirm_password')
    
    if not new_password or not confirm_password:
        flash('Please enter a password and confirm it', 'danger')
        return redirect(url_for('admin_view_user', user_id=user.id))
    
    if new_password != confirm_password:
        flash('Passwords do not match', 'danger')
        return redirect(url_for('admin_view_user', user_id=user.id))
    
    if len(new_password) < 8:
        flash('Password must be at least 8 characters long', 'danger')
        return redirect(url_for('admin_view_user', user_id=user.id))
    
    try:
        user.set_password(new_password)
        db.session.commit()
        flash(f'Password for {user.first_name} {user.last_name} ({user.email}) has been reset successfully', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error resetting password: {str(e)}', 'danger')
    
    return redirect(url_for('admin_view_user', user_id=user.id))

# Admin profile page
@app.route('/admin/profile')
@login_required
def admin_profile():
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    return render_template('admin_profile_fixed.html', admin=current_user)

# Admin change password
@app.route('/admin/change_password', methods=['POST'])
@login_required
def admin_change_password():
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    current_password = request.form.get('current_password')
    new_password = request.form.get('new_password')
    confirm_password = request.form.get('confirm_password')
    
    # Verify current password
    if not current_user.check_password(current_password):
        flash('Current password is incorrect', 'danger')
        return redirect(url_for('admin_profile'))
    
    if not new_password or not confirm_password:
        flash('Please enter a password and confirm it', 'danger')
        return redirect(url_for('admin_profile'))
    
    if new_password != confirm_password:
        flash('New passwords do not match', 'danger')
        return redirect(url_for('admin_profile'))
    
    if len(new_password) < 8:
        flash('Password must be at least 8 characters long', 'danger')
        return redirect(url_for('admin_profile'))
    
    if current_password == new_password:
        flash('New password must be different from current password', 'danger')
        return redirect(url_for('admin_profile'))
    
    try:
        current_user.set_password(new_password)
        db.session.commit()
        flash('Your password has been changed successfully', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error changing password: {str(e)}', 'danger')
    
    return redirect(url_for('admin_profile'))

# Admin Project Management
@app.route('/admin/add_project', methods=['POST'])
@login_required
def admin_add_project():
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    flash("Access denied. Admins cannot create projects from the dashboard.", 'danger')
    return redirect(url_for('dashboard_admin') + '#group-projects')
    
    try:
        project_title = request.form.get('project_title', '').strip()
        group_id = request.form.get('group_id', '').strip()
        supervisor_id = request.form.get('supervisor_id')
        student_ids = request.form.getlist('student_ids')
        
        # Validate project title is provided (required)
        if not project_title:
            flash('Project Title is required', 'danger')
            return redirect(url_for('dashboard'))
        
        # Auto-generate Group ID if not provided
        if not group_id:
            # Generate group ID from project title and timestamp
            import time
            group_id = f"G{int(time.time()) % 10000}"
        
        # Check if group_id already exists
        if StudentGroup.query.filter_by(group_id=group_id).first():
            flash(f'Group ID {group_id} already exists. Please use a different ID.', 'danger')
            return redirect(url_for('dashboard'))
        
        # Create new project group
        group = StudentGroup(
            group_id=group_id,
            project_title=project_title,
            supervisor_id=int(supervisor_id) if supervisor_id else None
        )
        
        db.session.add(group)
        db.session.flush()  # Flush to get the group ID without committing
        
        # Add selected students to the group (optional)
        if student_ids:
            for student_id in student_ids:
                group_member = GroupMember(user_id=int(student_id), group_id=group.id)
                db.session.add(group_member)
        
        db.session.commit()
        
        # Build success message
        message = f'Project "{project_title}" (ID: {group_id}) created successfully'
        
        if student_ids:
            message += f' with {len(student_ids)} student(s)'
        
        if supervisor_id:
            supervisor = User.query.get(int(supervisor_id))
            if supervisor:
                message += f' - Supervisor: {supervisor.first_name} {supervisor.last_name}'
        
        flash(message, 'success')
        
    except Exception as e:
        flash(f'Error creating project: {str(e)}', 'danger')
        db.session.rollback()
    
    # Always redirect back to admin dashboard - regardless of success or failure
    return redirect(url_for('dashboard'))

@app.route('/admin/edit_project/<int:project_id>', methods=['POST'])
@login_required
def admin_edit_project(project_id):
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    group = StudentGroup.query.get_or_404(project_id)
    
    try:
        group.group_id = request.form.get('group_id')
        group.project_title = request.form.get('project_title')
        supervisor_id = request.form.get('supervisor_id')
        group.supervisor_id = int(supervisor_id) if supervisor_id else None
        
        db.session.commit()
        flash(f'Project "{group.project_title}" updated successfully', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error updating project: {str(e)}', 'danger')
    return redirect(url_for('dashboard'))

@app.route('/admin/delete_project/<int:project_id>', methods=['POST'])
@login_required
def admin_delete_project(project_id):
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    group = StudentGroup.query.get_or_404(project_id)
    project_title = group.project_title
    
    try:
        # Delete ALL associated records (order matters for foreign key constraints)
        Viva.query.filter_by(group_id=group.id).delete()
        AssignedWork.query.filter_by(group_id=group.id).delete()
        Submission.query.filter_by(group_id=group.id).delete()
        ProjectMilestone.query.filter_by(group_id=group.id).delete()
        
        # ProjectDetails is one-to-one
        details = ProjectDetails.query.filter_by(group_id=group.id).first()
        if details:
            db.session.delete(details)
        
        # Scheduling records
        TeacherSchedule.query.filter_by(group_id=group.id).delete()
        RoomSchedule.query.filter_by(group_id=group.id).delete()
        
        # Original deletions
        GroupMember.query.filter_by(group_id=group.id).delete()
        Remark.query.filter_by(group_id=group.id).delete()
        ProjectStatus.query.filter_by(group_id=group.id).delete()
        
        # Delete the group project itself
        db.session.delete(group)
        db.session.commit()
        
        flash(f'Group project "{project_title}" has been deleted successfully.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error deleting group project: {str(e)}', 'danger')
    
    return redirect(url_for('dashboard'))

# Admin Group Management
@app.route('/admin/assign_member', methods=['POST'])
@login_required
def admin_assign_member():
    if current_user.role != "admin":
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': False, 'message': 'Access denied'})
        flash("Access denied.")
        return redirect(url_for('index'))
    
    group_id = request.form.get('group_id')
    student_ids = request.form.getlist('student_ids')  # Get list of multiple students
    
    # Validate inputs
    if not group_id or not student_ids:
        message = 'Missing required information'
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': False, 'message': message})
        flash(message, 'danger')
        return redirect(url_for('dashboard'))
    
    # Find the group
    group = StudentGroup.query.filter_by(id=group_id).first()
    if not group:
        message = 'Group not found'
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': False, 'message': message})
        flash(message, 'danger')
        return redirect(url_for('dashboard'))
    
    # Process multiple students
    added_students = []
    already_in_group = []
    not_found = []
    
    for student_id in student_ids:
        # Find the student
        student = User.query.filter_by(id=student_id, role='student').first()
        if not student:
            not_found.append(student_id)
            continue
        
        # Check if already in group
        if GroupMember.query.filter_by(user_id=student.id, group_id=group.id).first():
            already_in_group.append(f"{student.first_name} {student.last_name}")
            continue
        
        # Add student to group
        group_member = GroupMember(user_id=student.id, group_id=group.id)
        db.session.add(group_member)
        added_students.append(f"{student.first_name} {student.last_name}")
    
    # Commit all changes
    if added_students or already_in_group:
        db.session.commit()
    
    # Build response message
    message_parts = []
    if added_students:
        message_parts.append(f"✓ Added {len(added_students)} student(s): {', '.join(added_students)}")
    if already_in_group:
        message_parts.append(f"⚠️ {len(already_in_group)} student(s) already in group: {', '.join(already_in_group)}")
    if not_found:
        message_parts.append(f"❌ {len(not_found)} student(s) not found")
    
    full_message = " | ".join(message_parts) if message_parts else "No changes made"
    message_type = 'success' if added_students else ('warning' if already_in_group else 'danger')
    
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': bool(added_students), 'message': full_message})
    
    flash(full_message, message_type)
    return redirect(url_for('dashboard'))

# Get the list of students in a group
@app.route('/admin/group_members/<int:group_id>')
@login_required
def admin_group_members(group_id):
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    group = StudentGroup.query.get_or_404(group_id)

    # Get all members via relationship
    members = User.query.join(GroupMember).filter(GroupMember.group_id == group.id).all()

    approved_proposal = (
        ProjectProposal.query
        .filter_by(group_id=group.id, status='Approved')
        .order_by(ProjectProposal.updated_at.desc(), ProjectProposal.created_at.desc())
        .first()
    )

    supervisor_name = None
    if group.supervisor:
        supervisor_name = f"{group.supervisor.first_name} {group.supervisor.last_name}".strip()

    approved_by_name = None
    if approved_proposal and approved_proposal.coordinator:
        approved_by_name = f"{approved_proposal.coordinator.first_name} {approved_proposal.coordinator.last_name}".strip()

    return jsonify({
        'group_id': group.group_id,
        'project_title': group.project_title,
        'supervisor_name': supervisor_name,
        'proposal_title': approved_proposal.title if approved_proposal else None,
        'proposal_status': approved_proposal.status if approved_proposal else None,
        'proposal_accepted_by': approved_by_name,
        'members': [{
            'id': member.id,
            'name': f"{member.first_name} {member.last_name}",
            'email': member.email
        } for member in members]
    })

# Remove a student from a group
@app.route('/admin/remove_member', methods=['POST'])
@login_required
def admin_remove_member():
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    group_id = request.form.get('group_id')
    student_id = request.form.get('student_id')
    
    # Validate inputs
    if not group_id or not student_id:
        flash('Missing required information', 'danger')
        return redirect(url_for('dashboard'))
    
    # Delete the membership
    membership = GroupMember.query.filter_by(user_id=student_id, group_id=group_id).first()
    if membership:
        db.session.delete(membership)
        db.session.commit()
        flash('Student removed from group', 'success')
    else:
        flash('Student not found in group', 'danger')
    
    return redirect(url_for('dashboard'))

# Admin System Settings
@app.route('/admin/save_settings', methods=['POST'])
@login_required
def admin_save_settings():
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))

    settings_file = os.path.join(BACKEND_DIR, 'instance', 'admin_settings.json')
    existing_settings = {}
    try:
        if os.path.exists(settings_file):
            with open(settings_file, 'r', encoding='utf-8') as sf:
                existing_settings = json.load(sf) or {}
    except Exception:
        existing_settings = {}

    allowed_fields = (
        'systemName', 'timezone', 'dateFormat',
        'smtpServer', 'smtpPort', 'smtpUsername', 'emailFrom',
        'sessionTimeout', 'loginAttempts'
    )
    for field in allowed_fields:
        if field in request.form:
            existing_settings[field] = request.form.get(field, '').strip()

    try:
        os.makedirs(os.path.dirname(settings_file), exist_ok=True)
        with open(settings_file, 'w', encoding='utf-8') as sf:
            json.dump(existing_settings, sf, indent=2)
    except Exception as e:
        logging.warning(f"Could not persist admin_settings.json: {e}")

    flash('System settings updated successfully.', 'success')
    return redirect(url_for('dashboard_admin') + '#settings')

# ============================================
# BACKUP & RESTORE
# ============================================

@app.route('/admin/backup', methods=['GET'])
@login_required
def admin_backup():
    """Export all database tables as a downloadable JSON file."""
    if current_user.role != 'admin':
        flash('Access denied.', 'danger')
        return redirect(url_for('dashboard'))

    import io
    from datetime import date, time as dt_time

    def serialize(obj):
        """Convert a SQLAlchemy model instance to a dict."""
        d = {}
        for col in obj.__table__.columns:
            val = getattr(obj, col.name)
            if isinstance(val, (datetime.datetime, date)):
                val = val.isoformat()
            elif isinstance(val, dt_time):
                val = val.isoformat()
            d[col.name] = val
        return d

    data = {
        '_meta': {
            'exported_at': datetime.datetime.utcnow().isoformat(),
            'exported_by': current_user.email,
            'version': '1.0'
        },
        'users': [serialize(u) for u in User.query.all()],
        'student_groups': [serialize(g) for g in StudentGroup.query.all()],
        'group_members': [serialize(m) for m in GroupMember.query.all()],
        'project_statuses': [serialize(ps) for ps in ProjectStatus.query.all()],
        'project_proposals': [serialize(p) for p in ProjectProposal.query.all()],
        'project_milestones': [serialize(m) for m in ProjectMilestone.query.all()],
        'project_details': [serialize(d) for d in ProjectDetails.query.all()],
        'remarks': [serialize(r) for r in Remark.query.all()],
        'vivas': [serialize(v) for v in Viva.query.all()],
        'submissions': [serialize(s) for s in Submission.query.all()],
        'assigned_works': [serialize(w) for w in AssignedWork.query.all()],
        'notifications': [serialize(n) for n in Notification.query.all()],
        'teacher_usernames': [serialize(t) for t in TeacherUsername.query.all()],
        'resources': [serialize(r) for r in Resource.query.all()],
    }

    # Optional tables that may not exist
    try:
        data['time_slots'] = [serialize(t) for t in TimeSlot.query.all()]
        data['rooms'] = [serialize(r) for r in Room.query.all()]
        data['teacher_schedules'] = [serialize(s) for s in TeacherSchedule.query.all()]
        data['room_schedules'] = [serialize(s) for s in RoomSchedule.query.all()]
    except Exception:
        pass

    try:
        data['login_attempts'] = [serialize(la) for la in LoginAttempt.query.all()]
    except Exception:
        pass

    buf = io.BytesIO()
    buf.write(json.dumps(data, indent=2, default=str).encode('utf-8'))
    buf.seek(0)

    timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    response = app.response_class(
        buf.getvalue(),
        mimetype='application/json',
        headers={
            'Content-Disposition': f'attachment; filename=fyp_backup_{timestamp}.json'
        }
    )
    return response


@app.route('/admin/restore', methods=['POST'])
@login_required
def admin_restore():
    """Restore database from a JSON backup file."""
    if current_user.role != 'admin':
        flash('Access denied.', 'danger')
        return redirect(url_for('dashboard'))

    file = request.files.get('backup_file')
    if not file or not file.filename:
        flash('No file selected.', 'danger')
        return redirect(url_for('dashboard'))

    if not file.filename.endswith('.json'):
        flash('Invalid file format. Please upload a .json backup file.', 'danger')
        return redirect(url_for('dashboard'))

    try:
        data = json.loads(file.read().decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        flash('Invalid or corrupted backup file.', 'danger')
        return redirect(url_for('dashboard'))

    if '_meta' not in data or 'users' not in data:
        flash('This does not appear to be a valid backup file.', 'danger')
        return redirect(url_for('dashboard'))

    # Table restore order matters (parent tables first)
    model_map = {
        'users': User,
        'student_groups': StudentGroup,
        'group_members': GroupMember,
        'project_statuses': ProjectStatus,
        'project_proposals': ProjectProposal,
        'project_milestones': ProjectMilestone,
        'project_details': ProjectDetails,
        'remarks': Remark,
        'vivas': Viva,
        'submissions': Submission,
        'assigned_works': AssignedWork,
        'notifications': Notification,
        'teacher_usernames': TeacherUsername,
        'resources': Resource,
        'time_slots': TimeSlot,
        'rooms': Room,
        'teacher_schedules': TeacherSchedule,
        'room_schedules': RoomSchedule,
    }

    try:
        # Optional: also handle LoginAttempt
        try:
            model_map['login_attempts'] = LoginAttempt
        except NameError:
            pass

        restored_counts = {}

        # Clear existing data in reverse order (child tables first)
        for table_name in reversed(list(model_map.keys())):
            if table_name in data:
                model = model_map[table_name]
                try:
                    model.query.delete()
                except Exception:
                    pass

        db.session.commit()

        # Restore data
        for table_name, model in model_map.items():
            rows = data.get(table_name, [])
            if not rows:
                continue

            count = 0
            columns = {col.name for col in model.__table__.columns}
            for row in rows:
                # Only include keys that are actual columns
                filtered = {k: v for k, v in row.items() if k in columns}
                try:
                    obj = model(**filtered)
                    db.session.add(obj)
                    count += 1
                except Exception as e:
                    print(f"Restore skip {table_name} row: {e}")
                    continue

            restored_counts[table_name] = count

        db.session.commit()

        summary = ', '.join(f"{v} {k.replace('_', ' ')}" for k, v in restored_counts.items() if v > 0)
        flash(f'Backup restored successfully! Restored: {summary}', 'success')

    except Exception as e:
        db.session.rollback()
        flash(f'Error restoring backup: {str(e)}', 'danger')

    return redirect(url_for('dashboard'))


# ============================================
# RESOURCES MANAGEMENT
# ============================================

ALLOWED_RESOURCE_EXTENSIONS = {'pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'txt', 'zip', 'rar', 'png', 'jpg', 'jpeg', 'gif'}

def allowed_resource_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_RESOURCE_EXTENSIONS


@app.route('/resources/upload', methods=['POST'])
@login_required
def upload_resource():
    """Upload a new resource (admin, coordinator, or supervisor)."""
    if current_user.role not in ('admin', 'cordinator', 'teacher', 'supervisor'):
        flash('Access denied.', 'danger')
        return redirect(url_for('dashboard'))

    title = request.form.get('title', '').strip()
    description = request.form.get('description', '').strip()
    category = request.form.get('category', 'General').strip()
    file = request.files.get('resource_file')

    if not title:
        flash('Resource title is required.', 'danger')
        return redirect(url_for('dashboard'))

    if not file or not file.filename:
        flash('Please select a file to upload.', 'danger')
        return redirect(url_for('dashboard'))

    if not allowed_resource_file(file.filename):
        flash(f'Invalid file type. Allowed: {", ".join(ALLOWED_RESOURCE_EXTENSIONS)}', 'danger')
        return redirect(url_for('dashboard'))

    # Create resources subdirectory
    resources_dir = os.path.join(app.config['UPLOAD_FOLDER'], 'resources')
    os.makedirs(resources_dir, exist_ok=True)

    # Generate unique filename
    from werkzeug.utils import secure_filename as sec_fn
    original_filename = file.filename
    ext = original_filename.rsplit('.', 1)[1].lower()
    stored_filename = f"resource_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{sec_fn(original_filename)}"

    filepath = os.path.join(resources_dir, stored_filename)
    file.save(filepath)

    file_size = os.path.getsize(filepath)

    resource = Resource(
        title=title,
        description=description,
        category=category,
        filename=stored_filename,
        original_filename=original_filename,
        file_type=ext,
        file_size=file_size,
        uploaded_by=current_user.id
    )
    db.session.add(resource)
    db.session.commit()

    flash(f'Resource "{title}" uploaded successfully!', 'success')
    return redirect(url_for('dashboard') + '#resources')


@app.route('/resources/download/<int:resource_id>')
@login_required
def download_resource(resource_id):
    """Download a resource file."""
    resource = Resource.query.get_or_404(resource_id)
    resources_dir = os.path.join(app.config['UPLOAD_FOLDER'], 'resources')
    return send_from_directory(resources_dir, resource.filename, as_attachment=True, download_name=resource.original_filename)


@app.route('/resources/delete/<int:resource_id>', methods=['POST'])
@login_required
def delete_resource(resource_id):
    """Delete a resource (admin or the uploader)."""
    resource = Resource.query.get_or_404(resource_id)

    if current_user.role != 'admin' and current_user.id != resource.uploaded_by:
        flash('Access denied.', 'danger')
        return redirect(url_for('dashboard'))

    # Delete the file from disk
    resources_dir = os.path.join(app.config['UPLOAD_FOLDER'], 'resources')
    filepath = os.path.join(resources_dir, resource.filename)
    try:
        if os.path.exists(filepath):
            os.remove(filepath)
    except Exception:
        pass

    db.session.delete(resource)
    db.session.commit()

    flash(f'Resource "{resource.title}" deleted.', 'success')
    return redirect(url_for('dashboard') + '#resources')


# Admin Teacher Username Management
@app.route('/admin/teacher_usernames')
@login_required
def admin_teacher_usernames():
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    usernames = TeacherUsername.query.all()
    return jsonify([{
        'id': username.id,
        'username': username.username,
        'is_used': username.is_used,
        'user_id': username.user_id,
        'user_name': f"{username.user.first_name} {username.user.last_name}" if username.user else None,
        'created_at': username.created_at.isoformat() if username.created_at else None
    } for username in usernames])

@app.route('/admin/add_teacher_username', methods=['POST'])
@login_required
def admin_add_teacher_username():
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    raw_username = request.form.get('username')
    
    # Validate username
    if not raw_username or not raw_username.strip():
        flash('Username is required', 'danger')
        return redirect(url_for('dashboard'))
    
    username = raw_username.strip().lower()
    
    if not username:
        flash('Username is required', 'danger')
        return redirect(url_for('dashboard'))
    
    # Check if username already exists
    if TeacherUsername.query.filter_by(username=username).first():
        flash(f'Username {username} already exists', 'danger')
        return redirect(url_for('dashboard'))
    
    # Create new teacher username
    teacher_username = TeacherUsername(username=username)
    db.session.add(teacher_username)
    db.session.commit()
    
    flash(f'Teacher username {username} added successfully', 'success')
    return redirect(url_for('dashboard'))

@app.route('/admin/delete_teacher_username/<int:username_id>', methods=['POST'])
@login_required
def admin_delete_teacher_username(username_id):
    if current_user.role != "admin":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    username = TeacherUsername.query.get_or_404(username_id)
    
    # Check if username is already in use
    if username.is_used:
        flash('Cannot delete username that is already in use', 'danger')
        return redirect(url_for('dashboard'))
    
    db.session.delete(username)
    db.session.commit()
    
    flash(f'Teacher username {username.username} has been deleted', 'success')
    return redirect(url_for('dashboard'))

# Scheduling Routes
@app.route("/admin/scheduling", methods=["GET"])
@login_required
def admin_scheduling():
    if current_user.role != 'admin':
        flash('You do not have permission to access this page', 'danger')
        return redirect(url_for('dashboard'))
    
    # Get all rooms, time slots, cordinator, and groups
    rooms = Room.query.all()
    time_slots = TimeSlot.query.order_by(TimeSlot.day, TimeSlot.start_time).all()
    cordinator = User.query.filter(User.role.in_(['teacher', 'cordinator'])).all()
    groups = StudentGroup.query.all()
    
    # Get existing schedules
    teacher_schedules = TeacherSchedule.query.all()
    room_schedules = RoomSchedule.query.all()
    
    # Organize time slots by day for easier rendering
    days = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday']
    time_slots_by_day = {day: [] for day in days}
    
    for slot in time_slots:
        time_slots_by_day[slot.day].append(slot)
    
    # Create data structures for easier rendering in the template
    teacher_schedule_map = {}
    for ts in teacher_schedules:
        key = f"{ts.teacher_id}_{ts.time_slot_id}"
        teacher_schedule_map[key] = ts
    
    room_schedule_map = {}
    for rs in room_schedules:
        key = f"{rs.room_id}_{rs.time_slot_id}"
        room_schedule_map[key] = rs
    
    return render_template(
        'schedule_admin.html',
        rooms=rooms,
        time_slots=time_slots,
        time_slots_by_day=time_slots_by_day,
        cordinator=cordinator,
        groups=groups,
        teacher_schedule_map=teacher_schedule_map,
        room_schedule_map=room_schedule_map,
        days=days,
        can_manage_scheduling=False,
        can_manage_rooms=True
    )

@app.route("/admin/add_teacher_schedule", methods=["POST"])
@login_required
def admin_add_teacher_schedule():
    if current_user.role != 'admin':
        flash('You do not have permission to manage schedules', 'danger')
        return redirect(url_for('dashboard'))
    flash('Scheduling is view-only for admin.', 'warning')
    return redirect(url_for('admin_scheduling'))
    
    try:
        teacher_id = request.form.get('teacher_id')
        time_slot_id = request.form.get('time_slot_id')
        subject = request.form.get('subject')
        room_name = request.form.get('room_name')  # Get the room name
        class_name = request.form.get('class_name')  # Get the class name
        group_id = request.form.get('group_id')  # Get the group ID
        
        if not teacher_id or not time_slot_id or not subject or not room_name or not class_name or not group_id:
            flash('All fields are required', 'danger')
            return redirect(url_for('admin_scheduling'))
        
        # Verify teacher exists
        teacher = User.query.get(teacher_id)
        if not teacher:
            flash(f'Teacher with ID {teacher_id} does not exist', 'danger')
            return redirect(url_for('admin_scheduling'))
        
        # Verify time slot exists
        time_slot = TimeSlot.query.get(time_slot_id)
        if not time_slot:
            flash(f'Time slot with ID {time_slot_id} does not exist', 'danger')
            return redirect(url_for('admin_scheduling'))
        
        # Verify group exists
        group = StudentGroup.query.get(group_id)
        if not group:
            flash(f'Group with ID {group_id} does not exist', 'danger')
            return redirect(url_for('admin_scheduling'))
        
        # Find or create room with the given name
        room = Room.query.filter_by(name=room_name).first()
        if not room:
            room = Room(name=room_name, capacity=30)  # Default capacity of 30
            db.session.add(room)
            db.session.commit()
        
        room_id = room.id
        
        # Check if the teacher already has a schedule for this time slot
        existing_teacher_schedule = TeacherSchedule.query.filter_by(
            teacher_id=teacher_id,
            time_slot_id=time_slot_id
        ).first()
        
        if existing_teacher_schedule:
            flash('Teacher already has a schedule for this time slot', 'danger')
            return redirect(url_for('admin_scheduling'))
        
        # Check if the room already has a schedule for this time slot
        existing_room_schedule = RoomSchedule.query.filter_by(
            room_id=room_id,
            time_slot_id=time_slot_id
        ).first()
        
        if existing_room_schedule:
            flash('Room already has a schedule for this time slot', 'danger')
            return redirect(url_for('admin_scheduling'))
        
        # Create new teacher schedule
        teacher_schedule = TeacherSchedule(
            teacher_id=teacher_id,
            time_slot_id=time_slot_id,
            group_id=group_id,
            subject=subject,
            class_name=class_name
        )
        
        # Create new room schedule
        room_schedule = RoomSchedule(
            room_id=room_id,
            time_slot_id=time_slot_id,
            group_id=group_id,
            class_name=class_name
        )
        
        db.session.add(teacher_schedule)
        db.session.add(room_schedule)
        db.session.commit()
        
        logger.info(f"Schedule added by {current_user.email}: teacher={teacher_id}, slot={time_slot_id}, group={group_id}")
        flash('Teacher and room schedule added successfully', 'success')
        return redirect(url_for('admin_scheduling'))
    
    except ValueError as ve:
        db.session.rollback()
        logger.error(f"Validation error adding schedule: {str(ve)}")
        flash(f"Error adding schedule: {str(ve)}", 'danger')
        return redirect(url_for('admin_scheduling'))
    except Exception as e:
        db.session.rollback()
        logger.error(f"Unexpected error adding schedule: {str(e)}")
        flash(f"Unexpected error: {str(e)}", 'danger')
        return redirect(url_for('admin_scheduling'))

@app.route("/admin/delete_teacher_schedule/<int:schedule_id>", methods=["POST"])
@login_required
def admin_delete_teacher_schedule(schedule_id):
    if current_user.role != 'admin':
        flash('You do not have permission to manage schedules', 'danger')
        return redirect(url_for('dashboard'))
    flash('Scheduling is view-only for admin.', 'warning')
    return redirect(url_for('admin_scheduling'))
    
    try:
        # Get the teacher schedule
        schedule = TeacherSchedule.query.get_or_404(schedule_id)
        
        # Find any corresponding room schedules with the same time slot
        room_schedules = RoomSchedule.query.filter_by(time_slot_id=schedule.time_slot_id).all()
        
        # Delete the teacher schedule
        db.session.delete(schedule)
        
        # Delete the corresponding room schedules
        for room_schedule in room_schedules:
            db.session.delete(room_schedule)
        
        db.session.commit()
        
        flash('Teacher schedule and related room schedules deleted successfully', 'success')
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error deleting teacher schedule: {str(e)}")
        flash(f'Error deleting schedule: {str(e)}', 'danger')
        
    return redirect(url_for('admin_scheduling'))

@app.route("/admin/add_room_schedule", methods=["POST"])
@login_required
def admin_add_room_schedule():
    if current_user.role != 'admin':
        flash('You do not have permission to manage schedules', 'danger')
        return redirect(url_for('dashboard'))
    flash('Scheduling is view-only for admin.', 'warning')
    return redirect(url_for('admin_scheduling'))
    
    room_id = request.form.get('room_id')
    time_slot_id = request.form.get('time_slot_id')
    class_name = request.form.get('class_name')
    teacher_id = request.form.get('teacher_id')  # Get teacher_id if provided
    subject = request.form.get('subject')  # Get subject if provided
    
    if not room_id or not time_slot_id or not class_name:
        flash('Room, time slot, and class name are required', 'danger')
        return redirect(url_for('admin_scheduling'))
    
    # Check if the room already has a schedule for this time slot
    existing_room_schedule = RoomSchedule.query.filter_by(
        room_id=room_id,
        time_slot_id=time_slot_id
    ).first()
    
    if existing_room_schedule:
        flash('Room already has a schedule for this time slot', 'danger')
        return redirect(url_for('admin_scheduling'))
    
    # Create new room schedule
    room_schedule = RoomSchedule(
        room_id=room_id,
        time_slot_id=time_slot_id,
        class_name=class_name
    )
    
    db.session.add(room_schedule)
    
    # If teacher and subject are provided, create teacher schedule too
    if teacher_id and subject:
        # Check if the teacher already has a schedule for this time slot
        existing_teacher_schedule = TeacherSchedule.query.filter_by(
            teacher_id=teacher_id,
            time_slot_id=time_slot_id
        ).first()
        
        if not existing_teacher_schedule:
            teacher_schedule = TeacherSchedule(
                teacher_id=teacher_id,
                time_slot_id=time_slot_id,
                subject=subject
            )
            db.session.add(teacher_schedule)
            db.session.commit()
            flash('Room schedule and teacher schedule added successfully', 'success')
        else:
            db.session.commit()
            flash('Room schedule added, but teacher already has a schedule for this time slot', 'warning')
    else:
        db.session.commit()
        flash('Room schedule added successfully', 'success')
    
    return redirect(url_for('admin_scheduling'))

@app.route("/admin/delete_room_schedule/<int:schedule_id>", methods=["POST"])
@login_required
def admin_delete_room_schedule(schedule_id):
    if current_user.role != 'admin':
        flash('You do not have permission to manage schedules', 'danger')
        return redirect(url_for('dashboard'))
    flash('Scheduling is view-only for admin.', 'warning')
    return redirect(url_for('admin_scheduling'))
    
    try:
        # Get the room schedule
        schedule = RoomSchedule.query.get_or_404(schedule_id)
        
        # Delete the room schedule
        db.session.delete(schedule)
        db.session.commit()
        
        flash('Room schedule deleted successfully', 'success')
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error deleting room schedule: {str(e)}")
        flash(f'Error deleting room schedule: {str(e)}', 'danger')
        
    return redirect(url_for('admin_scheduling'))

# Room Management Routes
@app.route("/admin/add_room", methods=["POST"])
@login_required
def admin_add_room():
    if current_user.role != 'admin':
        flash('You do not have permission to manage rooms', 'danger')
        return redirect(url_for('dashboard'))
    
    room_name = request.form.get('room_name', '').strip()
    capacity = request.form.get('capacity', 30, type=int)
    description = request.form.get('description', '').strip()
    
    if not room_name:
        flash('Room name is required', 'danger')
        return redirect(url_for('admin_scheduling'))
    
    # Check if room already exists
    existing_room = Room.query.filter_by(name=room_name).first()
    if existing_room:
        flash(f'Room "{room_name}" already exists', 'warning')
        return redirect(url_for('admin_scheduling'))
    
    try:
        room = Room(name=room_name, capacity=capacity, description=description if description else None)
        db.session.add(room)
        db.session.commit()
        flash(f'Room "{room_name}" added successfully', 'success')
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error adding room: {str(e)}")
        flash(f'Error adding room: {str(e)}', 'danger')
    
    return redirect(url_for('admin_scheduling'))


@app.route("/admin/delete_room/<int:room_id>", methods=["POST"])
@login_required
def admin_delete_room(room_id):
    if current_user.role != 'admin':
        flash('You do not have permission to manage rooms', 'danger')
        return redirect(url_for('dashboard'))
    
    try:
        room = Room.query.get_or_404(room_id)
        room_name = room.name
        
        # Delete all room schedules for this room first
        RoomSchedule.query.filter_by(room_id=room_id).delete()
        
        db.session.delete(room)
        db.session.commit()
        flash(f'Room "{room_name}" and its schedules deleted successfully', 'success')
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error deleting room: {str(e)}")
        flash(f'Error deleting room: {str(e)}', 'danger')
    
    return redirect(url_for('admin_scheduling'))


# Viva Scheduling Routes
@app.route("/admin/viva_scheduling", methods=["GET"])
@login_required
def admin_viva_scheduling():
    if current_user.role != 'admin':
        flash('You do not have permission to access this page', 'danger')
        return redirect(url_for('dashboard'))
    
    # Get all student groups, teachers, and rooms
    groups = StudentGroup.query.all()
    teachers = User.query.filter(User.role.in_(['teacher', 'cordinator', 'supervisor'])).all()
    rooms = Room.query.all()
    
    # Get all scheduled vivas
    vivas = Viva.query.order_by(Viva.scheduled_date, Viva.scheduled_time).all()
    
    # Get today's date for minimum date in date picker
    today = datetime.datetime.now().strftime('%Y-%m-%d')
    
    return render_template(
        'viva_scheduling.html',
        groups=groups,
        teachers=teachers,
        rooms=rooms,
        vivas=vivas,
        today=today,
        can_manage_viva=False
    )

@app.route("/admin/schedule_viva", methods=["POST"])
@login_required
def admin_schedule_viva():
    if current_user.role != 'admin':
        flash('You do not have permission to manage vivas', 'danger')
        return redirect(url_for('dashboard'))
    flash('Viva scheduling is view-only for admin.', 'warning')
    return redirect(url_for('admin_viva_scheduling'))
    
    # Get form data
    group_id = request.form.get('group_id')
    teacher_id = request.form.get('teacher_id')
    scheduled_date_str = request.form.get('scheduled_date')
    scheduled_time_str = request.form.get('scheduled_time')
    duration_minutes = request.form.get('duration_minutes', 30)
    location = request.form.get('location')
    notes = request.form.get('notes', '')
    
    # Validate required fields
    if not group_id or not teacher_id or not scheduled_date_str or not scheduled_time_str or not location:
        flash('All fields are required except notes', 'danger')
        return redirect(url_for('admin_viva_scheduling'))
    
    # Parse the date
    scheduled_date = datetime.datetime.strptime(scheduled_date_str, '%Y-%m-%d').date()
    
    # Create new viva
    viva = Viva(
        group_id=group_id,
        teacher_id=teacher_id,
        scheduled_date=scheduled_date,
        scheduled_time=scheduled_time_str,
        duration_minutes=duration_minutes,
        location=location,
        notes=notes,
        status='Scheduled'
    )
    
    db.session.add(viva)
    db.session.commit()
    
    # Also create/update ProjectStatus to show in cordinator dashboard
    project_status = ProjectStatus.query.filter_by(group_id=group_id, teacher_id=teacher_id).first()
    if not project_status:
        project_status = ProjectStatus(
            group_id=group_id,
            teacher_id=teacher_id,
            status='Pending'
        )
        db.session.add(project_status)
        db.session.commit()
    
    flash('Viva scheduled successfully', 'success')
    return redirect(url_for('admin_viva_scheduling'))

@app.route("/admin/delete_viva/<int:viva_id>", methods=["POST"])
@login_required
def admin_delete_viva(viva_id):
    if current_user.role != 'admin':
        flash('You do not have permission to manage vivas', 'danger')
        return redirect(url_for('dashboard'))
    flash('Viva scheduling is view-only for admin.', 'warning')
    return redirect(url_for('admin_viva_scheduling'))
    
    viva = Viva.query.get_or_404(viva_id)
    db.session.delete(viva)
    db.session.commit()
    
    flash('Viva deleted successfully', 'success')
    return redirect(url_for('admin_viva_scheduling'))

@app.route("/api/check_availability", methods=["GET"])
@login_required
def check_availability():
    """API to check teacher and room availability for scheduling vivas."""
    # Get request parameters
    teacher_id = request.args.get('teacher_id')
    date_str = request.args.get('date')
    room_id = None
    room_name = request.args.get('room_id')
    
    if not teacher_id or not date_str:
        return jsonify({
            'error': 'Missing required parameters',
            'available_slots': []
        }), 400
    
    try:
        # Parse the date string
        check_date = datetime.datetime.strptime(date_str, '%Y-%m-%d').date()
        day_of_week = check_date.strftime('%A')  # Convert date to day name (Monday, Tuesday, etc.)
        
        # Get all time slots
        time_slots = TimeSlot.query.filter_by(day=day_of_week).order_by(TimeSlot.start_time).all()
        time_slot_map = {ts.id: ts for ts in time_slots}
        
        # Get teacher's regular classes for that day of the week
        teacher_classes = TeacherSchedule.query.filter_by(teacher_id=teacher_id).all()
        teacher_busy_times = []
        
        # Add teacher's classes to busy times
        for cls in teacher_classes:
            time_slot = time_slot_map.get(cls.time_slot_id)
            if time_slot and time_slot.day == day_of_week:
                teacher_busy_times.append({
                    'start': time_slot.start_time,
                    'end': time_slot.end_time,
                    'reason': f"Teaching {cls.subject}"
                })
        
        # Get teacher's existing vivas on that date
        teacher_vivas = Viva.query.filter_by(
            teacher_id=teacher_id,
            scheduled_date=check_date,
            status='Scheduled'
        ).all()
        
        # Add teacher's vivas to busy times
        for viva in teacher_vivas:
            start_time = viva.scheduled_time
            # Calculate end time based on duration
            start_dt = datetime.datetime.strptime(start_time, '%H:%M')
            end_dt = start_dt + datetime.timedelta(minutes=int(viva.duration_minutes))
            end_time = end_dt.strftime('%H:%M')
            
            teacher_busy_times.append({
                'start': start_time,
                'end': end_time,
                'reason': f"Evaluating group {viva.group.group_id}"
            })
        
        # Check room availability if room_name is provided
        room_busy_times = []
        if room_name:
            # Get room's ID by name
            room = Room.query.filter_by(name=room_name).first()
            if room:
                room_id = room.id
            
            if room_id:
                # Get room's regular classes
                room_classes = RoomSchedule.query.filter_by(room_id=room_id).all()
                
                # Add room's classes to busy times
                for cls in room_classes:
                    time_slot = time_slot_map.get(cls.time_slot_id)
                    if time_slot and time_slot.day == day_of_week:
                        room_busy_times.append({
                            'start': time_slot.start_time,
                            'end': time_slot.end_time,
                            'reason': f"Room booked for {cls.class_name}"
                        })
                
                # Get room's existing vivas
                room_vivas = Viva.query.filter_by(
                    location=room.name,
                    scheduled_date=check_date,
                    status='Scheduled'
                ).all()
                
                # Add room's vivas to busy times
                for viva in room_vivas:
                    start_time = viva.scheduled_time
                    # Calculate end time based on duration
                    start_dt = datetime.datetime.strptime(start_time, '%H:%M')
                    end_dt = start_dt + datetime.timedelta(minutes=int(viva.duration_minutes))
                    end_time = end_dt.strftime('%H:%M')
                    
                    room_busy_times.append({
                        'start': start_time,
                        'end': end_time,
                        'reason': f"Room booked for viva (Group {viva.group.group_id})"
                    })
        
        # Combine all busy times
        busy_times = teacher_busy_times + room_busy_times
        
        # Generate available time slots (9 AM to 5 PM in 30-minute increments)
        all_slots = []
        current_time = datetime.datetime.strptime('09:00', '%H:%M')
        end_of_day = datetime.datetime.strptime('17:00', '%H:%M')
        
        while current_time < end_of_day:
            slot_start = current_time.strftime('%H:%M')
            current_time += datetime.timedelta(minutes=30)
            slot_end = current_time.strftime('%H:%M')
            
            # Check if this slot overlaps with any busy time
            is_available = True
            conflicts = []
            
            for busy in busy_times:
                busy_start = datetime.datetime.strptime(busy['start'], '%H:%M')
                busy_end = datetime.datetime.strptime(busy['end'], '%H:%M')
                
                # Fix the overlap detection logic - check if the slot overlaps with busy time
                slot_start_dt = datetime.datetime.strptime(slot_start, '%H:%M')
                slot_end_dt = datetime.datetime.strptime(slot_end, '%H:%M')
                
                # A slot overlaps if:
                # 1. Slot start is within busy period (busy_start <= slot_start < busy_end), OR
                # 2. Slot end is within busy period (busy_start < slot_end <= busy_end), OR
                # 3. Slot completely contains busy period (slot_start <= busy_start && slot_end >= busy_end)
                if ((busy_start <= slot_start_dt and slot_start_dt < busy_end) or
                    (busy_start < slot_end_dt and slot_end_dt <= busy_end) or
                    (slot_start_dt <= busy_start and slot_end_dt >= busy_end)):
                    is_available = False
                    conflicts.append(busy['reason'])
            
            all_slots.append({
                'start': slot_start,
                'end': slot_end,
                'available': is_available,
                'conflicts': conflicts
            })
        
        return jsonify({
            'busy_times': busy_times,
            'available_slots': [slot for slot in all_slots if slot['available']]
        })
    
    except Exception as e:
        return jsonify({
            'error': str(e),
            'available_slots': []
        }), 500

@app.route("/teacher/schedule", methods=["GET"])
@login_required
def teacher_schedule():
    if current_user.role not in ('teacher', 'cordinator'):
        flash('You do not have permission to access this page', 'danger')
        return redirect(url_for('dashboard'))
    
    # Get coordinator/teacher schedule
    schedules = TeacherSchedule.query.filter_by(teacher_id=current_user.id).all()
    time_slots = {ts.id: ts for ts in TimeSlot.query.all()}
    
    # Organize schedules by day for easier rendering
    days = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday']
    schedules_by_day = {day: [] for day in days}
    
    for schedule in schedules:
        time_slot = time_slots.get(schedule.time_slot_id)
        if time_slot and time_slot.day in schedules_by_day:
            schedules_by_day[time_slot.day].append({
                'id': schedule.id,
                'time': f"{time_slot.start_time} - {time_slot.end_time}",
                'subject': schedule.subject or schedule.class_name or 'Scheduled Class',
                'class_name': schedule.class_name or ''
            })
    for day in days:
        schedules_by_day[day].sort(key=lambda s: s['time'])
    
    return render_template(
        'schedule_teacher.html',
        schedules_by_day=schedules_by_day,
        days=days
    )

@app.route("/student/schedule", methods=["GET"])
@login_required
def student_schedule():
    if current_user.role != 'student':
        flash('You do not have permission to access this page', 'danger')
        return redirect(url_for('dashboard'))
    
    # Get all room schedules (in a real app, you'd filter by the student's enrolled classes)
    room_schedules = RoomSchedule.query.all()
    
    # Get all time slots and rooms for reference
    time_slots = {ts.id: ts for ts in TimeSlot.query.all()}
    rooms = {r.id: r for r in Room.query.all()}
    
    # Get teacher information for each schedule
    teacher_schedules = TeacherSchedule.query.all()
    teacher_map = {}
    for ts in teacher_schedules:
        key = f"{ts.time_slot_id}"
        teacher = User.query.get(ts.teacher_id)
        if teacher:
            teacher_map[key] = {
                'name': f"{teacher.first_name} {teacher.last_name}",
                'subject': ts.subject
            }
    
    # Organize schedules by day for easier rendering
    days = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday']
    schedules_by_day = {day: [] for day in days}
    
    for schedule in room_schedules:
        if schedule.time_slot_id in time_slots and schedule.room_id in rooms:
            time_slot = time_slots[schedule.time_slot_id]
            room = rooms[schedule.room_id]
            
            # Get teacher info if available
            teacher_info = teacher_map.get(f"{schedule.time_slot_id}", None)
            teacher_name = teacher_info['name'] if teacher_info else "No teacher assigned"
            subject = teacher_info['subject'] if teacher_info else schedule.class_name
            
            schedules_by_day[time_slot.day].append({
                'id': schedule.id,
                'time': f"{time_slot.start_time} - {time_slot.end_time}",
                'class_name': schedule.class_name,
                'room': room.name,
                'teacher': teacher_name,
                'subject': subject
            })
    
    # Add easy status labels for daily schedules
    now = datetime.datetime.now().time()
    for day in days:
        for schedule in schedules_by_day[day]:
            try:
                start_time_str, end_time_str = [t.strip() for t in schedule['time'].split('-')]
                start_time = datetime.datetime.strptime(start_time_str, '%H:%M').time()
                end_time = datetime.datetime.strptime(end_time_str, '%H:%M').time()
                if start_time <= now <= end_time:
                    schedule['status'] = 'Ongoing'
                elif now < start_time:
                    schedule['status'] = 'Upcoming'
                else:
                    schedule['status'] = 'Completed'
            except ValueError:
                schedule['status'] = 'Upcoming'
    
    # Sort each day's schedules by time
    for day in days:
        schedules_by_day[day].sort(key=lambda x: x['time'])
    
    # Week and date metadata (supports week_offset navigation)
    week_offset = request.args.get('week', 0, type=int)
    today = datetime.datetime.now().strftime('%A')
    tomorrow = (datetime.datetime.now() + timedelta(days=1)).strftime('%A')
    today_date = datetime.date.today()
    week_start = today_date - timedelta(days=(today_date.weekday() + 1) % 7) + timedelta(weeks=week_offset)
    week_labels = []
    for idx, day in enumerate(days):
        date_obj = week_start + timedelta(days=idx)
        week_labels.append({
            'day': day,
            'date': date_obj.strftime('%d %b')
        })

    # Student's scheduled vivas
    student_vivas = []
    membership = GroupMember.query.filter_by(user_id=current_user.id).first()
    if membership:
        student_vivas = Viva.query.filter_by(group_id=membership.group_id).order_by(Viva.scheduled_date.asc(), Viva.scheduled_time.asc()).all()
    
    today_schedules = schedules_by_day.get(today, [])
    tomorrow_schedules = schedules_by_day.get(tomorrow, [])
    today_class_count = len(today_schedules)
    week_class_count = sum(len(schedules_by_day[day]) for day in days)
    total_hours = 0.0
    for day in days:
        for schedule in schedules_by_day[day]:
            try:
                start_time_str, end_time_str = [t.strip() for t in schedule['time'].split('-')]
                start_dt = datetime.datetime.strptime(start_time_str, '%H:%M')
                end_dt = datetime.datetime.strptime(end_time_str, '%H:%M')
                total_hours += max((end_dt - start_dt).seconds / 3600.0, 0)
            except ValueError:
                continue
    total_hours = round(total_hours, 1)
    total_slots = len(time_slots)
    free_periods = max(total_slots - week_class_count, 0)
    today_message = f"You have {today_class_count} class{'es' if today_class_count != 1 else ''} today."
    
    return render_template(
        'schedule_student.html',
        schedules_by_day=schedules_by_day,
        days=days,
        week_labels=week_labels,
        week_offset=week_offset,
        today=today,
        tomorrow=tomorrow,
        today_schedules=today_schedules,
        tomorrow_schedules=tomorrow_schedules,
        today_class_count=today_class_count,
        week_class_count=week_class_count,
        total_hours=total_hours,
        free_periods=free_periods,
        today_message=today_message,
        student_vivas=student_vivas
    )

# Define a helper function to safely recreate database tables
def recreate_tables():
    print("Recreating database tables due to schema change...")
    db.drop_all()
    db.create_all()
    print("Database tables recreated.")
    
    try:
        # Check if admin user already exists
        admin = User.query.filter_by(email='admin@example.com').first()
        if not admin:
            # Create initial users
            admin = User(email='admin@example.com', first_name='Admin', last_name='User', role='admin')
            admin.set_password('admin123')
            db.session.add(admin)
            
            # Create a sample teacher
            teacher = User(email='teacher@example.com', first_name='John', last_name='Smith', role='cordinator')
            teacher.set_password('teacher123')
            db.session.add(teacher)
            
            # Create a sample supervisor
            supervisor = User(email='supervisor@example.com', first_name='David', last_name='Johnson', role='supervisor')
            supervisor.set_password('supervisor123')
            db.session.add(supervisor)
            
            # Create a sample student
            student = User(email='student@example.com', first_name='Sarah', last_name='Johnson', role='student')
            student.set_password('student123')
            db.session.add(student)
            
            db.session.commit()
            print("Sample users created.")
    except Exception as e:
        db.session.rollback()
        print(f"Error creating sample users: {str(e)}")

# Helper function to fix the Viva table
def fix_viva_table():
    print("Trying to fix Viva table...")
    try:
        # Check if Viva table exists but has wrong schema
        inspector = inspect(db.engine)
        if 'viva' in inspector.get_table_names():
            # Get columns in the existing Viva table
            columns = [col['name'] for col in inspector.get_columns('viva')]
            
            # If scheduled_time is missing, recreate just the Viva table
            if 'scheduled_time' not in columns:
                print("Viva table exists but missing scheduled_time column. Recreating table...")
                Viva.__table__.drop(db.engine)
                Viva.__table__.create(db.engine)
                print("Viva table recreated successfully.")
            else:
                print("Viva table schema looks correct.")
        else:
            print("Viva table doesn't exist. Creating it...")
            Viva.__table__.create(db.engine)
            print("Viva table created successfully.")
        
        return True
    except Exception as e:
        print(f"Error fixing Viva table: {str(e)}")
        return False

@app.route('/teacher/assigned_groups')
@login_required
def teacher_assigned_groups():
    """View all project groups assigned to the coordinator/teacher for evaluation"""
    if current_user.role not in ('teacher', 'cordinator'):
        flash('Access denied. This page is only for coordinators.', 'danger')
        return redirect(url_for('dashboard'))
    
    # Get all status entries for this teacher
    status_entries = ProjectStatus.query.filter_by(teacher_id=current_user.id).all()
    
    # Get the unique groups
    group_ids = set(entry.group_id for entry in status_entries)
    groups = StudentGroup.query.filter(StudentGroup.id.in_(group_ids)).all()
    
    # Count statistics
    pending_count = sum(1 for entry in status_entries if entry.status == 'Pending')
    accepted_count = sum(1 for entry in status_entries if entry.status == 'Accepted')
    conditionally_accepted_count = sum(1 for entry in status_entries if entry.status == 'Conditionally Accepted')
    deferred_count = sum(1 for entry in status_entries if entry.status == 'Deferred')
    
    # Get upcoming viva examinations
    upcoming_vivas = Viva.query.filter_by(
        teacher_id=current_user.id,
        status='Scheduled'
    ).filter(Viva.scheduled_date >= datetime.datetime.now().date()).all()
    
    # Helper function to get status entry for a specific group and teacher
    def get_status_entry(group_id, teacher_id):
        return ProjectStatus.query.filter_by(
            group_id=group_id,
            teacher_id=teacher_id
        ).first()
    
    return render_template(
        'teacher_assigned_groups.html',
        groups=groups,
        pending_count=pending_count,
        accepted_count=accepted_count + conditionally_accepted_count,
        deferred_count=deferred_count,
        upcoming_vivas=upcoming_vivas,
        get_status_entry=get_status_entry
    )



@app.route('/teacher/viva_history')
@login_required
def teacher_viva_history():
    """View history of viva evaluations and feedback"""
    if current_user.role not in ('teacher', 'cordinator'):
        flash('Access denied. This page is only for coordinators.', 'danger')
        return redirect(url_for('dashboard'))
    
    # Get status entries with filtering options
    query = ProjectStatus.query.filter_by(teacher_id=current_user.id)
    
    # Apply filters if provided
    status = request.args.get('status')
    if status:
        query = query.filter_by(status=status)
    
    date_from = request.args.get('date_from')
    date_to = request.args.get('date_to')
    
    if date_from:
        date_from = datetime.datetime.strptime(date_from, '%Y-%m-%d')
        query = query.filter(ProjectStatus.updated_at >= date_from)
    
    if date_to:
        date_to = datetime.datetime.strptime(date_to, '%Y-%m-%d')
        date_to = date_to + datetime.timedelta(days=1)  # Include the end date
        query = query.filter(ProjectStatus.updated_at <= date_to)
    
    search = request.args.get('search')
    if search:
        # Join with StudentGroup to search by group ID or project title
        query = query.join(StudentGroup).filter(
            or_(
                StudentGroup.group_id.ilike(f'%{search}%'),
                StudentGroup.project_title.ilike(f'%{search}%')
            )
        )
    
    # Order by most recent first
    status_entries = query.order_by(ProjectStatus.updated_at.desc()).all()
    
    return render_template(
        'teacher_viva_history.html',
        status_entries=status_entries
    )

@app.route('/supervisor/add_project', methods=['POST'])
@login_required
def supervisor_add_project():
    flash("Project groups are created by Department Coordinators via Group Formation.", 'info')
    return redirect(url_for('add_project_and_group') if current_user.role in ('cordinator', 'teacher') else url_for('dashboard'))

@app.route('/add_project_and_group', methods=['GET', 'POST'])
@login_required
def add_project_and_group():
    """Coordinator-owned workflow for forming a student group (max 2 students) and assigning a supervisor."""
    allowed_roles = {"cordinator", "teacher"}
    if current_user.role not in allowed_roles:
        flash("Access denied. Only Department Coordinators can create FYP groups.", 'danger')
        return redirect(url_for('dashboard'))
    
    assigned_students = db.session.query(GroupMember.user_id).all()
    assigned_ids = [student[0] for student in assigned_students]
    
    available_students = User.query.filter(User.role == 'student')
    if assigned_ids:
        available_students = available_students.filter(~User.id.in_(assigned_ids))

    if current_user.department:
        dept_lower = current_user.department.strip().lower()
        available_students = available_students.filter(
            db.func.lower(db.func.trim(User.department)) == dept_lower
        )
    
    students = available_students.order_by(User.first_name.asc(), User.last_name.asc()).all()
    
    supervisors_query = User.query.filter(User.role == 'supervisor')
    if current_user.department:
        dept_lower = current_user.department.strip().lower()
        supervisors_query = supervisors_query.filter(
            db.func.lower(db.func.trim(User.department)) == dept_lower
        )
    supervisors = supervisors_query.order_by(User.first_name.asc(), User.last_name.asc()).all()
    
    if request.method == 'POST':
        group_id = request.form.get('group_id', '').strip()
        selected_students = request.form.getlist('selected_students')
        supervisor_id = request.form.get('supervisor_id', '').strip()
        group_leader = request.form.get('group_leader', '').strip()

        if not group_id:
            flash('Group ID is required', 'danger')
            return render_template('add_project_and_group.html', students=students, supervisors=supervisors)

        if not selected_students:
            flash('At least one student must be selected for the group', 'danger')
            return render_template('add_project_and_group.html', students=students, supervisors=supervisors)

        if len(selected_students) > 2:
            flash('A maximum of 2 students can be assigned to one FYP group', 'danger')
            return render_template('add_project_and_group.html', students=students, supervisors=supervisors)

        if not group_leader:
            flash('A group leader must be selected', 'danger')
            return render_template('add_project_and_group.html', students=students, supervisors=supervisors)

        if not supervisor_id:
            flash('A supervisor must be selected for the group', 'danger')
            return render_template('add_project_and_group.html', students=students, supervisors=supervisors)

        if group_leader not in selected_students:
            flash('The selected leader must be one of the chosen group members', 'danger')
            return render_template('add_project_and_group.html', students=students, supervisors=supervisors)

        if StudentGroup.query.filter_by(group_id=group_id).first():
            flash(f'Group ID {group_id} already exists', 'danger')
            return render_template('add_project_and_group.html', students=students, supervisors=supervisors)

        selected_supervisor = User.query.get(int(supervisor_id))
        if not selected_supervisor or selected_supervisor.role != 'supervisor':
            flash('Please select a valid supervisor', 'danger')
            return render_template('add_project_and_group.html', students=students, supervisors=supervisors)

        group = StudentGroup(
            group_id=group_id,
            project_title='Pending Project Details',
            project_description=None,
            supervisor_id=selected_supervisor.id
        )
        
        db.session.add(group)
        db.session.commit()
        
        leader_id = int(group_leader)
        leader_user = User.query.get(leader_id)
        for student_id in selected_students:
            db.session.add(GroupMember(
                user_id=int(student_id),
                group_id=group.id,
                is_leader=(int(student_id) == leader_id)
            ))
        
        db.session.commit()
        
        leader_name = f'{leader_user.first_name} {leader_user.last_name}' if leader_user else 'selected student'
        flash(f'Group "{group_id}" created with {len(selected_students)} student(s) and leader {leader_name}.', 'success')
        return redirect(url_for('complete_project_details', group_id=group.id))
    
    return render_template('add_project_and_group.html', students=students, supervisors=supervisors)

@app.route('/create_full_project', methods=['GET', 'POST'])
@login_required
def create_full_project():
    """Add project details to an existing pending group"""
    allowed_roles = {"admin", "supervisor", "cordinator", "teacher"}
    if current_user.role not in allowed_roles:
        flash("Access denied. Only admins, supervisors, and coordinators can create projects.", 'danger')
        return redirect(url_for('index'))
    
    # Get only pending groups supervised by current user
    pending_groups = StudentGroup.query.filter(
        StudentGroup.supervisor_id == current_user.id,
        StudentGroup.project_title == 'Pending Project Details'
    ).all()
    
    # Get only actual supervisors (exclude coordinators) and exclude those with 2+ active projects
    available_supervisors = []
    all_supervisors = User.query.filter(User.role == 'supervisor').all()
    
    for supervisor in all_supervisors:
        active_count = StudentGroup.query.filter(
            StudentGroup.supervisor_id == supervisor.id,
            StudentGroup.project_title != 'Pending Project Details'
        ).count()
        
        # Only include if they have less than 2 active projects
        if active_count < 2:
            available_supervisors.append({
                'supervisor': supervisor,
                'active_count': active_count
            })
    
    if request.method == 'POST':
        group_id_str = request.form.get('group_id', '').strip()
        project_title = request.form.get('project_title', '').strip()
        project_description = request.form.get('project_description', '').strip()
        major = request.form.get('major', '').strip()
        supervisor_id_str = request.form.get('supervisor_id', '').strip()
        
        # Validate inputs
        if not group_id_str:
            flash('Group is required', 'danger')
            return render_template('create_full_project.html', pending_groups=pending_groups, available_supervisors=available_supervisors)
        
        if not project_title:
            flash('Project Title is required', 'danger')
            return render_template('create_full_project.html', pending_groups=pending_groups, available_supervisors=available_supervisors)
        
        if not supervisor_id_str:
            flash('Supervisor is required', 'danger')
            return render_template('create_full_project.html', pending_groups=pending_groups, available_supervisors=available_supervisors)

        # Get the group
        group = StudentGroup.query.get(int(group_id_str))
        if not group or group.supervisor_id != current_user.id or group.project_title != 'Pending Project Details':
            flash('Invalid group selected', 'danger')
            return render_template('create_full_project.html', pending_groups=pending_groups, available_supervisors=available_supervisors)
        
        # Get the supervisor and verify they can take on another project
        supervisor = User.query.get(int(supervisor_id_str))
        if not supervisor:
            flash('Invalid supervisor selected', 'danger')
            return render_template('create_full_project.html', pending_groups=pending_groups, available_supervisors=available_supervisors)
        
        # Count active projects for this supervisor
        active_count = StudentGroup.query.filter(
            StudentGroup.supervisor_id == supervisor.id,
            StudentGroup.project_title != 'Pending Project Details'
        ).count()
        
        if active_count >= 2:
            flash(f'Supervisor {supervisor.first_name} {supervisor.last_name} is already assigned to 2 projects', 'danger')
            return render_template('create_full_project.html', pending_groups=pending_groups, available_supervisors=available_supervisors)

        # Update group with project details and assign new supervisor
        group.project_title = project_title
        group.project_description = project_description or None
        group.supervisor_id = supervisor.id
        
        # Create or update ProjectDetails
        details = ProjectDetails.query.filter_by(group_id=group.id).first()
        if not details:
            details = ProjectDetails(
                group_id=group.id,
                description=project_description or None,
                major=major or None,
                progress=0
            )
            db.session.add(details)
        else:
            details.description = project_description or details.description
            details.major = major or details.major
        
        db.session.commit()
        
        flash(f'Project "{project_title}" for group "{group.group_id}" assigned to {supervisor.first_name} {supervisor.last_name}', 'success')
        return redirect(url_for('dashboard_cordinator'))
    
    return render_template('create_full_project.html', pending_groups=pending_groups, available_supervisors=available_supervisors)

@app.route('/complete_project_details/<int:group_id>', methods=['GET', 'POST'])
@login_required
def complete_project_details(group_id):
    allowed_roles = {"supervisor", "cordinator", "teacher"}
    if current_user.role not in allowed_roles:
        flash("Access denied. Only coordinators and assigned supervisors can complete project details.", 'danger')
        return redirect(url_for('dashboard'))

    group = StudentGroup.query.get_or_404(group_id)

    if current_user.role in ('cordinator', 'teacher'):
        if not _coordinator_owns_group(group, current_user):
            flash("Access denied. You can only complete project details for groups in your department.", 'danger')
            return redirect(url_for('dashboard_cordinator'))
    elif current_user.role == 'supervisor' and group.supervisor_id != current_user.id:
        flash("Access denied. You can only complete project details for your assigned groups.", 'danger')
        return redirect(url_for('dashboard_supervisor'))

    if request.method == 'POST':
        project_title = request.form.get('project_title', '').strip()
        project_description = request.form.get('project_description', '').strip()
        major = request.form.get('major', '').strip()

        if not project_title:
            flash('Project title is required', 'danger')
            return render_template('add_project_details.html', group=group)

        group.project_title = project_title
        group.project_description = project_description or None

        details = ProjectDetails.query.filter_by(group_id=group.id).first()
        if not details:
            details = ProjectDetails(
                group_id=group.id,
                description=project_description or None,
                major=major or None,
                progress=0
            )
            db.session.add(details)
        else:
            details.description = project_description or details.description
            details.major = major or details.major

        db.session.commit()
        flash(f'Project details for group "{group.group_id}" saved successfully.', 'success')
        return redirect(url_for('dashboard') + '#assigned-groups')

    return render_template('add_project_details.html', group=group)

@app.route('/supervisor/edit_project/<int:project_id>', methods=['POST'])
@login_required
def supervisor_edit_project(project_id):
    if current_user.role not in ('supervisor', 'cordinator', 'teacher'):
        flash("Access denied.", 'danger')
        return redirect(url_for('dashboard'))
    
    group = StudentGroup.query.get_or_404(project_id)
    
    if current_user.role in ('cordinator', 'teacher'):
        if not _coordinator_owns_group(group, current_user):
            flash("You can only edit projects in your department.", 'danger')
            return redirect(url_for('dashboard_cordinator') + '#assigned-groups')
    elif current_user.role == 'supervisor' and group.supervisor_id != current_user.id:
        flash("You don't have permission to edit this project.", 'danger')
        return redirect(url_for('dashboard_supervisor'))
    
    if request.form.get('group_id'):
        group.group_id = request.form.get('group_id').strip()
    if request.form.get('project_title'):
        group.project_title = request.form.get('project_title').strip()
    if 'project_description' in request.form:
        group.project_description = request.form.get('project_description', '').strip() or None
    if current_user.role in ('cordinator', 'teacher') and request.form.get('supervisor_id'):
        sup = User.query.get(request.form.get('supervisor_id', type=int))
        if sup and sup.role == 'supervisor':
            group.supervisor_id = sup.id
    
    db.session.commit()
    flash(f'Project "{group.project_title}" updated successfully.', 'success')
    return redirect(url_for('dashboard') + '#assigned-groups')

@app.route('/supervisor/delete_project/<int:project_id>', methods=['POST'])
@login_required
def supervisor_delete_project(project_id):
    allowed_roles = {"cordinator", "teacher", "admin"}
    if current_user.role not in allowed_roles:
        flash("Access denied. Only Department Coordinators or Admins can delete FYP groups.", 'danger')
        return redirect(url_for('dashboard'))
    
    group = StudentGroup.query.get_or_404(project_id)
    
    if current_user.role in ("cordinator", "teacher") and not _coordinator_owns_group(group, current_user):
        flash("You can only delete groups within your department.", 'danger')
        return redirect(url_for('dashboard_cordinator') + '#assigned-groups')
    
    project_title = group.project_title
    
    try:
        # Full cascade delete across all dependent records
        remark_ids = [r.id for r in Remark.query.filter_by(group_id=group.id).all()]
        if remark_ids:
            RemarkResponse.query.filter(RemarkResponse.remark_id.in_(remark_ids)).delete(synchronize_session=False)
        Remark.query.filter_by(group_id=group.id).delete()
        Viva.query.filter_by(group_id=group.id).delete()
        AssignedWork.query.filter_by(group_id=group.id).delete()
        Submission.query.filter_by(group_id=group.id).delete()
        ProjectMilestone.query.filter_by(group_id=group.id).delete()
        ProjectProposal.query.filter_by(group_id=group.id).delete()
        ProjectStatus.query.filter_by(group_id=group.id).delete()
        TeacherSchedule.query.filter_by(group_id=group.id).delete()
        RoomSchedule.query.filter_by(group_id=group.id).delete()
        ProjectDetails.query.filter_by(group_id=group.id).delete()
        GroupMember.query.filter_by(group_id=group.id).delete()
        db.session.delete(group)
        db.session.commit()
        flash(f'Group project "{project_title}" has been deleted successfully.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error deleting group project: {str(e)}', 'danger')
    
    return redirect(url_for('dashboard') + '#assigned-groups')

@app.route('/supervisor/assign_member', methods=['POST'])
@login_required
def supervisor_assign_member():
    if current_user.role != "supervisor":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    group_id = request.form.get('group_id')
    student_id = request.form.get('student_id')
    
    # Validate inputs
    if not group_id or not student_id:
        flash('Missing required information', 'danger')
        return redirect(url_for('dashboard'))
    
    # Find the group
    group = StudentGroup.query.filter_by(id=group_id).first()
    if not group:
        flash('Group not found', 'danger')
        return redirect(url_for('dashboard'))
    
    # Verify the supervisor owns this project
    if group.supervisor_id != current_user.id:
        flash("You don't have permission to modify this project.", 'danger')
        return redirect(url_for('dashboard'))
    
    # Find the student
    student = User.query.filter_by(id=student_id, role='student').first()
    if not student:
        flash('Student not found', 'danger')
        return redirect(url_for('dashboard'))
    
    # Check if the student is already in another group
    existing_membership = GroupMember.query.filter_by(user_id=student.id).first()
    if existing_membership and existing_membership.group_id != int(group_id):
        flash(f'Student is already assigned to another group', 'danger')
        return redirect(url_for('dashboard'))
    
    # Check if the group already has 2 members (maximum allowed)
    current_members = GroupMember.query.filter_by(group_id=group.id).count()
    if current_members >= 2:
        flash(f'Group already has the maximum of 2 members', 'danger')
        return redirect(url_for('dashboard'))
    
    # Create a GroupMember relationship if it doesn't already exist
    if not GroupMember.query.filter_by(user_id=student.id, group_id=group.id).first():
        group_member = GroupMember(user_id=student.id, group_id=group.id)
        db.session.add(group_member)
        db.session.commit()
        flash(f'Student {student.first_name} {student.last_name} added to group {group.group_id}', 'success')
    else:
        flash(f'Student already in the group', 'warning')
    
    return redirect(url_for('dashboard'))

@app.route('/supervisor/remove_member', methods=['POST'])
@login_required
def supervisor_remove_member():
    if current_user.role != "supervisor":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    group_id = request.form.get('group_id')
    student_id = request.form.get('student_id')
    
    # Validate inputs
    if not group_id or not student_id:
        flash('Missing required information', 'danger')
        return redirect(url_for('dashboard'))
    
    # Find the group
    group = StudentGroup.query.get_or_404(group_id)
    
    # Verify the supervisor owns this project
    if group.supervisor_id != current_user.id:
        flash("You don't have permission to modify this project.", 'danger')
        return redirect(url_for('dashboard'))
    
    # Delete the membership
    membership = GroupMember.query.filter_by(user_id=student_id, group_id=group_id).first()
    if membership:
        db.session.delete(membership)
        db.session.commit()
        flash('Student removed from group', 'success')
    else:
        flash('Student not found in group', 'danger')
    
    return redirect(url_for('dashboard'))

@app.route('/supervisor/group_members/<int:group_id>')
@login_required
def supervisor_group_members(group_id):
    if current_user.role != "supervisor":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    group = StudentGroup.query.get_or_404(group_id)
    
    # Verify the supervisor owns this project
    if group.supervisor_id != current_user.id:
        return jsonify([])
    
    # Get all members via relationship
    members = User.query.join(GroupMember).filter(GroupMember.group_id == group.id).all()
    
    return jsonify([{
        'id': member.id,
        'name': f"{member.first_name} {member.last_name}",
        'email': member.email
    } for member in members])

@app.route('/supervisor/available_students')
@login_required
def supervisor_available_students():
    if current_user.role != "supervisor":
        flash("Access denied.")
        return redirect(url_for('index'))
    
    # Get all students who are not assigned to any group
    assigned_students = db.session.query(GroupMember.user_id).all()
    assigned_ids = [student[0] for student in assigned_students]
    
    available_students = User.query.filter(User.role == 'student')
    if assigned_ids:
        available_students = available_students.filter(~User.id.in_(assigned_ids))
    
    students = available_students.all()
    
    return jsonify([{
        'id': student.id,
        'name': f"{student.first_name} {student.last_name}",
        'email': student.email
    } for student in students])

# Report Routes
@app.route('/admin/generate_user_summary', methods=['GET'])
@login_required
def generate_user_summary():
    if current_user.role != 'admin':
        flash('Access denied', 'danger')
        return redirect(url_for('dashboard'))
    
    # Generate user summary report in Excel format
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    import io
    from flask import Response
    
    wb = Workbook()
    ws = wb.active
    ws.title = "User Summary"
    
    # Define styles
    header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=12)
    summary_fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
    summary_font = Font(bold=True, size=11)
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    
    # Summary section
    all_users = User.query.all()
    students_count = len([u for u in all_users if u.role == 'student'])
    cordinator_count = len([u for u in all_users if u.role == 'cordinator'])
    supervisors_count = len([u for u in all_users if u.role == 'supervisor'])
    admins_count = len([u for u in all_users if u.role == 'admin'])
    
    # Add title
    ws['A1'] = "USER SUMMARY REPORT"
    ws['A1'].font = Font(bold=True, size=14, color="FFFFFF")
    ws['A1'].fill = PatternFill(start_color="203864", end_color="203864", fill_type="solid")
    ws['A1'].alignment = Alignment(horizontal='left', vertical='center')
    ws.merge_cells('A1:B1')
    ws.row_dimensions[1].height = 25
    
    # Summary statistics
    row = 3
    ws[f'A{row}'] = "User Role"
    ws[f'B{row}'] = "Count"
    
    for cell in [ws[f'A{row}'], ws[f'B{row}']]:
        cell.fill = header_fill
        cell.font = header_font
        cell.border = thin_border
        cell.alignment = Alignment(horizontal='center', vertical='center')
    
    row += 1
    summary_data = [
        ('Students', students_count),
        ('cordinator', cordinator_count),
        ('Supervisors', supervisors_count),
        ('Admins', admins_count),
        ('TOTAL', len(all_users))
    ]
    
    for role, count in summary_data:
        ws[f'A{row}'] = role
        ws[f'B{row}'] = count
        
        for cell in [ws[f'A{row}'], ws[f'B{row}']]:
            cell.border = thin_border
            cell.alignment = Alignment(horizontal='left', vertical='center')
            if role == 'TOTAL':
                cell.font = summary_font
                cell.fill = summary_fill
        
        row += 1
    
    # Add detailed user list
    row += 2
    ws[f'A{row}'] = "DETAILED USER LIST"
    ws[f'A{row}'].font = Font(bold=True, size=12, color="FFFFFF")
    ws[f'A{row}'].fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    ws.merge_cells(f'A{row}:H{row}')
    ws.row_dimensions[row].height = 20
    
    row += 1
    headers = ['ID', 'Email', 'First Name', 'Last Name', 'Role', 'Program', 'Semester', 'Created Date']
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=row, column=col_num)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = thin_border
    
    # Add user data
    row += 1
    for user in all_users:
        ws.cell(row=row, column=1).value = user.id
        ws.cell(row=row, column=2).value = user.email
        ws.cell(row=row, column=3).value = user.first_name
        ws.cell(row=row, column=4).value = user.last_name
        ws.cell(row=row, column=5).value = user.role.upper() if user.role else ""
        ws.cell(row=row, column=6).value = user.program or ""
        ws.cell(row=row, column=7).value = user.semester or ""
        ws.cell(row=row, column=8).value = user.created_at.strftime('%Y-%m-%d %H:%M:%S') if user.created_at else ""
        
        # Apply borders and alternating colors
        for col_num in range(1, 9):
            cell = ws.cell(row=row, column=col_num)
            cell.border = thin_border
            if row % 2 == 0:
                cell.fill = PatternFill(start_color="E8F0F8", end_color="E8F0F8", fill_type="solid")
            cell.alignment = Alignment(horizontal='left', vertical='center')
        
        row += 1
    
    # Auto adjust column widths
    column_widths = [8, 25, 15, 15, 12, 12, 12, 20]
    for col_num, width in enumerate(column_widths, 1):
        ws.column_dimensions[get_column_letter(col_num)].width = width
    
    # Save to bytes
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    return Response(
        output.getvalue(),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': f'attachment; filename=user_summary_{datetime.datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'}
    )

@app.route('/admin/generate_project_status', methods=['GET'])
@login_required
def generate_project_status():
    if current_user.role != 'admin':
        flash('Access denied', 'danger')
        return redirect(url_for('dashboard'))
    
    # Generate project status report in Excel format
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    import io
    from flask import Response
    
    wb = Workbook()
    ws = wb.active
    ws.title = "Project Status"
    
    # Define styles
    header_fill = PatternFill(start_color="70AD47", end_color="70AD47", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=12)
    summary_fill = PatternFill(start_color="E2EFD9", end_color="E2EFD9", fill_type="solid")
    summary_font = Font(bold=True, size=11)
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    
    # Summary section
    statuses = ['Pending', 'Accepted', 'Conditionally Accepted', 'Deferred']
    
    # Add title
    ws['A1'] = "PROJECT STATUS REPORT"
    ws['A1'].font = Font(bold=True, size=14, color="FFFFFF")
    ws['A1'].fill = PatternFill(start_color="548235", end_color="548235", fill_type="solid")
    ws['A1'].alignment = Alignment(horizontal='left', vertical='center')
    ws.merge_cells('A1:B1')
    ws.row_dimensions[1].height = 25
    
    # Status summary
    row = 3
    ws[f'A{row}'] = "Status"
    ws[f'B{row}'] = "Count"
    
    for cell in [ws[f'A{row}'], ws[f'B{row}']]:
        cell.fill = header_fill
        cell.font = header_font
        cell.border = thin_border
        cell.alignment = Alignment(horizontal='center', vertical='center')
    
    row += 1
    total_projects = 0
    
    # Get the latest status per group for accurate counting
    all_groups = StudentGroup.query.all()
    all_ps = ProjectStatus.query.order_by(ProjectStatus.created_at.desc()).all()
    latest_statuses = {}
    for ps in all_ps:
        if ps.group_id not in latest_statuses:
            latest_statuses[ps.group_id] = ps.status
    # Groups without any status record count as 'Pending'
    for g in all_groups:
        if g.id not in latest_statuses:
            latest_statuses[g.id] = 'Pending'
    
    for status in statuses:
        count = list(latest_statuses.values()).count(status)
        total_projects += count
        
        ws[f'A{row}'] = status
        ws[f'B{row}'] = count
        
        for cell in [ws[f'A{row}'], ws[f'B{row}']]:
            cell.border = thin_border
            cell.alignment = Alignment(horizontal='left', vertical='center')
        
        row += 1
    
    # Total
    ws[f'A{row}'] = "TOTAL PROJECTS"
    ws[f'B{row}'] = total_projects
    
    for cell in [ws[f'A{row}'], ws[f'B{row}']]:
        cell.border = thin_border
        cell.font = summary_font
        cell.fill = summary_fill
        cell.alignment = Alignment(horizontal='left', vertical='center')
    
    # Add detailed project list
    row += 2
    ws[f'A{row}'] = "PROJECT DETAILS"
    ws[f'A{row}'].font = Font(bold=True, size=12, color="FFFFFF")
    ws[f'A{row}'].fill = PatternFill(start_color="70AD47", end_color="70AD47", fill_type="solid")
    ws.merge_cells(f'A{row}:F{row}')
    ws.row_dimensions[row].height = 20
    
    row += 1
    headers = ['Group ID', 'Project Title', 'Supervisor', 'Status', 'Feedback', 'Updated Date']
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=row, column=col_num)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = thin_border
    
    # Add project data
    row += 1
    groups = StudentGroup.query.all()
    for group in groups:
        status_record = ProjectStatus.query.filter_by(group_id=group.id).first()
        supervisor_name = f"{group.supervisor.first_name} {group.supervisor.last_name}" if group.supervisor else "Unassigned"
        
        ws.cell(row=row, column=1).value = group.group_id
        ws.cell(row=row, column=2).value = group.project_title
        ws.cell(row=row, column=3).value = supervisor_name
        ws.cell(row=row, column=4).value = status_record.status if status_record else "No Status"
        ws.cell(row=row, column=5).value = status_record.feedback if status_record else ""
        ws.cell(row=row, column=6).value = status_record.updated_at.strftime('%Y-%m-%d %H:%M:%S') if status_record and status_record.updated_at else ""
        
        # Apply borders and alternating colors
        for col_num in range(1, 7):
            cell = ws.cell(row=row, column=col_num)
            cell.border = thin_border
            if row % 2 == 0:
                cell.fill = PatternFill(start_color="F0F8F0", end_color="F0F8F0", fill_type="solid")
            cell.alignment = Alignment(horizontal='left', vertical='top', wrap_text=True)
        
        row += 1
    
    # Auto adjust column widths
    column_widths = [12, 25, 20, 18, 30, 20]
    for col_num, width in enumerate(column_widths, 1):
        ws.column_dimensions[get_column_letter(col_num)].width = width
    
    # Save to bytes
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    return Response(
        output.getvalue(),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': f'attachment; filename=project_status_{datetime.datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'}
    )

@app.route('/admin/generate_evaluation_summary', methods=['GET'])
@login_required
def generate_evaluation_summary():
    if current_user.role != 'admin':
        flash('Access denied', 'danger')
        return redirect(url_for('dashboard'))
    
    # Generate evaluation summary report in Excel format
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    import io
    from flask import Response
    
    wb = Workbook()
    
    # Define styles
    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=12)
    title_fill = PatternFill(start_color="2F5233", end_color="2F5233", fill_type="solid")
    title_font = Font(bold=True, size=14, color="FFFFFF")
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    
    # Sheet 1: Evaluation Summary
    ws1 = wb.active
    ws1.title = "Evaluations"
    
    # Title
    ws1['A1'] = "EVALUATION SUMMARY REPORT"
    ws1['A1'].font = title_font
    ws1['A1'].fill = title_fill
    ws1.merge_cells('A1:F1')
    ws1.row_dimensions[1].height = 25
    
    # Headers for evaluations
    row = 3
    headers1 = ['Group ID', 'Project Title', 'Evaluator', 'Status', 'Feedback', 'Evaluation Date']
    for col_num, header in enumerate(headers1, 1):
        cell = ws1.cell(row=row, column=col_num)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = thin_border
    
    # Add project evaluation data
    row = 4
    project_statuses = ProjectStatus.query.all()
    for ps in project_statuses:
        group = StudentGroup.query.get(ps.group_id)
        teacher = User.query.get(ps.teacher_id)
        
        if group and teacher:
            ws1.cell(row=row, column=1).value = group.group_id
            ws1.cell(row=row, column=2).value = group.project_title
            ws1.cell(row=row, column=3).value = f"{teacher.first_name} {teacher.last_name}"
            ws1.cell(row=row, column=4).value = ps.status
            ws1.cell(row=row, column=5).value = ps.feedback or ""
            ws1.cell(row=row, column=6).value = ps.created_at.strftime('%Y-%m-%d %H:%M:%S') if ps.created_at else ""
            
            # Apply borders and alternating colors
            for col_num in range(1, 7):
                cell = ws1.cell(row=row, column=col_num)
                cell.border = thin_border
                if row % 2 == 0:
                    cell.fill = PatternFill(start_color="E7E6E6", end_color="E7E6E6", fill_type="solid")
                cell.alignment = Alignment(horizontal='left', vertical='top', wrap_text=True)
            
            row += 1
    
    # Auto adjust columns for sheet 1
    column_widths1 = [12, 25, 20, 18, 30, 20]
    for col_num, width in enumerate(column_widths1, 1):
        ws1.column_dimensions[get_column_letter(col_num)].width = width
    
    # Sheet 2: Viva Examinations
    ws2 = wb.create_sheet("Viva Examinations")
    
    # Title
    ws2['A1'] = "VIVA EXAMINATION SCHEDULE"
    ws2['A1'].font = title_font
    ws2['A1'].fill = title_fill
    ws2.merge_cells('A1:G1')
    ws2.row_dimensions[1].height = 25
    
    # Headers for vivas
    row = 3
    headers2 = ['Group ID', 'Project Title', 'Examiner', 'Scheduled Date', 'Scheduled Time', 'Location', 'Status']
    for col_num, header in enumerate(headers2, 1):
        cell = ws2.cell(row=row, column=col_num)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = thin_border
    
    # Add viva data
    row = 4
    vivas = Viva.query.all()
    for viva in vivas:
        group = StudentGroup.query.get(viva.group_id)
        examiner = User.query.get(viva.teacher_id)
        
        if group and examiner:
            ws2.cell(row=row, column=1).value = group.group_id
            ws2.cell(row=row, column=2).value = group.project_title
            ws2.cell(row=row, column=3).value = f"{examiner.first_name} {examiner.last_name}"
            ws2.cell(row=row, column=4).value = viva.scheduled_date.strftime('%Y-%m-%d') if viva.scheduled_date else ""
            ws2.cell(row=row, column=5).value = viva.scheduled_time
            ws2.cell(row=row, column=6).value = viva.location or ""
            ws2.cell(row=row, column=7).value = viva.status
            
            # Apply borders and alternating colors
            for col_num in range(1, 8):
                cell = ws2.cell(row=row, column=col_num)
                cell.border = thin_border
                if row % 2 == 0:
                    cell.fill = PatternFill(start_color="E7E6E6", end_color="E7E6E6", fill_type="solid")
                cell.alignment = Alignment(horizontal='left', vertical='top', wrap_text=True)
            
            row += 1
    
    # Auto adjust columns for sheet 2
    column_widths2 = [12, 25, 20, 15, 15, 20, 12]
    for col_num, width in enumerate(column_widths2, 1):
        ws2.column_dimensions[get_column_letter(col_num)].width = width
    
    # Save to bytes
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    return Response(
        output.getvalue(),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': f'attachment; filename=evaluation_summary_{datetime.datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'}
    )

@app.route('/admin/export_user_data', methods=['GET'])
@login_required
def export_user_data():
    if current_user.role != 'admin':
        flash('Access denied', 'danger')
        return redirect(url_for('dashboard'))
    
    # Export user data in Excel format
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    import io
    from flask import Response
    
    wb = Workbook()
    ws = wb.active
    ws.title = "Users"
    
    # Define styles
    header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=12)
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    
    # Add headers
    headers = ['ID', 'Email', 'First Name', 'Last Name', 'Role', 'Program', 'Semester', 'Created Date']
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_num)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = thin_border
    
    # Add data
    all_users = User.query.all()
    for row_num, user in enumerate(all_users, 2):
        ws.cell(row=row_num, column=1).value = user.id
        ws.cell(row=row_num, column=2).value = user.email
        ws.cell(row=row_num, column=3).value = user.first_name
        ws.cell(row=row_num, column=4).value = user.last_name
        ws.cell(row=row_num, column=5).value = user.role.upper() if user.role else ""
        ws.cell(row=row_num, column=6).value = user.program or ""
        ws.cell(row=row_num, column=7).value = user.semester or ""
        ws.cell(row=row_num, column=8).value = user.created_at.strftime('%Y-%m-%d %H:%M:%S') if user.created_at else ""
        
        # Apply borders and alternating colors
        for col_num in range(1, 9):
            cell = ws.cell(row=row_num, column=col_num)
            cell.border = thin_border
            if row_num % 2 == 0:
                cell.fill = PatternFill(start_color="E8F0F8", end_color="E8F0F8", fill_type="solid")
            cell.alignment = Alignment(horizontal='left', vertical='center')
    
    # Auto adjust column widths
    column_widths = [8, 25, 15, 15, 12, 12, 12, 20]
    for col_num, width in enumerate(column_widths, 1):
        ws.column_dimensions[get_column_letter(col_num)].width = width
    
    # Save to bytes
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    return Response(
        output.getvalue(),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': f'attachment; filename=user_data_{datetime.datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'}
    )

@app.route('/admin/export_project_data', methods=['GET'])
@login_required
def export_project_data():
    if current_user.role != 'admin':
        flash('Access denied', 'danger')
        return redirect(url_for('dashboard'))
    
    # Export project data in Excel format
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    import io
    from flask import Response
    
    wb = Workbook()
    ws = wb.active
    ws.title = "Projects"
    
    # Define styles
    header_fill = PatternFill(start_color="70AD47", end_color="70AD47", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=12)
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    
    # Add headers
    headers = ['Group ID', 'Project Title', 'Description', 'Supervisor', 'Status', 'Feedback', 'Created', 'Updated']
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_num)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        cell.border = thin_border
    
    # Add data
    groups = StudentGroup.query.all()
    for row_num, group in enumerate(groups, 2):
        supervisor_name = f"{group.supervisor.first_name} {group.supervisor.last_name}" if group.supervisor else "Unassigned"
        status_record = ProjectStatus.query.filter_by(group_id=group.id).order_by(ProjectStatus.created_at.desc()).first()
        
        ws.cell(row=row_num, column=1).value = group.group_id
        ws.cell(row=row_num, column=2).value = group.project_title
        ws.cell(row=row_num, column=3).value = group.project_description or ""
        ws.cell(row=row_num, column=4).value = supervisor_name
        ws.cell(row=row_num, column=5).value = status_record.status if status_record else "No Status"
        ws.cell(row=row_num, column=6).value = status_record.feedback if status_record else ""
        ws.cell(row=row_num, column=7).value = group.created_at.strftime('%Y-%m-%d %H:%M:%S') if group.created_at else ""
        ws.cell(row=row_num, column=8).value = group.updated_at.strftime('%Y-%m-%d %H:%M:%S') if group.updated_at else ""
        
        # Apply borders and alternating colors
        for col_num in range(1, 9):
            cell = ws.cell(row=row_num, column=col_num)
            cell.border = thin_border
            if row_num % 2 == 0:
                cell.fill = PatternFill(start_color="F0F8F0", end_color="F0F8F0", fill_type="solid")
            cell.alignment = Alignment(horizontal='left', vertical='top', wrap_text=True)
    
    # Auto adjust column widths
    column_widths = [12, 25, 30, 20, 18, 25, 20, 20]
    for col_num, width in enumerate(column_widths, 1):
        ws.column_dimensions[get_column_letter(col_num)].width = width
    
    # Save to bytes
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    return Response(
        output.getvalue(),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': f'attachment; filename=project_data_{datetime.datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'}
    )

@app.route('/admin/export_evaluation_data', methods=['GET'])
@login_required
def export_evaluation_data():
    if current_user.role != 'admin':
        flash('Access denied', 'danger')
        return redirect(url_for('dashboard'))
    
    # Export evaluation data in Excel format
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    import io
    from flask import Response
    
    wb = Workbook()
    
    # Define styles
    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=12)
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    
    # Sheet 1: Project Evaluations
    ws1 = wb.active
    ws1.title = "Project Evaluations"
    
    headers1 = ['Group ID', 'Project Title', 'Evaluator', 'Status', 'Feedback', 'Evaluation Date']
    for col_num, header in enumerate(headers1, 1):
        cell = ws1.cell(row=1, column=col_num)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = thin_border
    
    # Add project evaluation data
    project_statuses = ProjectStatus.query.all()
    for row_num, ps in enumerate(project_statuses, 2):
        group = StudentGroup.query.get(ps.group_id)
        teacher = User.query.get(ps.teacher_id)
        
        if group and teacher:
            ws1.cell(row=row_num, column=1).value = group.group_id
            ws1.cell(row=row_num, column=2).value = group.project_title
            ws1.cell(row=row_num, column=3).value = f"{teacher.first_name} {teacher.last_name}"
            ws1.cell(row=row_num, column=4).value = ps.status
            ws1.cell(row=row_num, column=5).value = ps.feedback or ""
            ws1.cell(row=row_num, column=6).value = ps.created_at.strftime('%Y-%m-%d %H:%M:%S') if ps.created_at else ""
            
            # Apply borders and alternating colors
            for col_num in range(1, 7):
                cell = ws1.cell(row=row_num, column=col_num)
                cell.border = thin_border
                if row_num % 2 == 0:
                    cell.fill = PatternFill(start_color="E7E6E6", end_color="E7E6E6", fill_type="solid")
                cell.alignment = Alignment(horizontal='left', vertical='top', wrap_text=True)
    
    # Auto adjust columns
    column_widths1 = [12, 25, 20, 18, 30, 20]
    for col_num, width in enumerate(column_widths1, 1):
        ws1.column_dimensions[get_column_letter(col_num)].width = width
    
    # Sheet 2: Viva Examinations
    ws2 = wb.create_sheet("Viva Examinations")
    
    headers2 = ['Group ID', 'Project Title', 'Examiner', 'Scheduled Date', 'Scheduled Time', 'Location', 'Status']
    for col_num, header in enumerate(headers2, 1):
        cell = ws2.cell(row=1, column=col_num)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = thin_border
    
    # Add viva data
    vivas = Viva.query.all()
    for row_num, viva in enumerate(vivas, 2):
        group = StudentGroup.query.get(viva.group_id)
        examiner = User.query.get(viva.teacher_id)
        
        if group and examiner:
            ws2.cell(row=row_num, column=1).value = group.group_id
            ws2.cell(row=row_num, column=2).value = group.project_title
            ws2.cell(row=row_num, column=3).value = f"{examiner.first_name} {examiner.last_name}"
            ws2.cell(row=row_num, column=4).value = viva.scheduled_date.strftime('%Y-%m-%d') if viva.scheduled_date else ""
            ws2.cell(row=row_num, column=5).value = viva.scheduled_time
            ws2.cell(row=row_num, column=6).value = viva.location or ""
            ws2.cell(row=row_num, column=7).value = viva.status
            
            # Apply borders and alternating colors
            for col_num in range(1, 8):
                cell = ws2.cell(row=row_num, column=col_num)
                cell.border = thin_border
                if row_num % 2 == 0:
                    cell.fill = PatternFill(start_color="E7E6E6", end_color="E7E6E6", fill_type="solid")
                cell.alignment = Alignment(horizontal='left', vertical='top', wrap_text=True)
    
    # Auto adjust columns
    column_widths2 = [12, 25, 20, 15, 15, 20, 12]
    for col_num, width in enumerate(column_widths2, 1):
        ws2.column_dimensions[get_column_letter(col_num)].width = width
    
    # Save to bytes
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    return Response(
        output.getvalue(),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': f'attachment; filename=evaluation_data_{datetime.datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'}
    )

@app.route('/admin/login_activity')
@login_required
def login_activity():
    if current_user.role != 'admin':
        flash('Access denied', 'danger')
        return redirect(url_for('dashboard'))
    
    # Get login activity statistics and filters
    page = request.args.get('page', 1, type=int)
    per_page = 20
    search_query = request.args.get('search', '').strip()
    status_filter = request.args.get('status', 'all').strip()

    query = LoginAttempt.query
    if search_query:
        term = f"%{search_query}%"
        query = query.filter(
            db.or_(
                LoginAttempt.email.ilike(term),
                LoginAttempt.ip_address.ilike(term)
            )
        )
    if status_filter == 'success':
        query = query.filter(LoginAttempt.success == True)
    elif status_filter == 'failed':
        query = query.filter(LoginAttempt.success == False)

    # Get paginated login attempts
    login_attempts = query.order_by(LoginAttempt.timestamp.desc()).paginate(page=page, per_page=per_page, error_out=False)
    
    # Get statistics
    total_logins = LoginAttempt.query.filter_by(success=True).count()
    total_failed = LoginAttempt.query.filter_by(success=False).count()
    unique_users = db.session.query(LoginAttempt.email).distinct().count()
    
    # Last 24 hours & 7-day chart breakdown
    from datetime import datetime, timedelta
    now_dt = datetime.utcnow()
    last_24h = now_dt - timedelta(hours=24)
    logins_24h = LoginAttempt.query.filter(
        LoginAttempt.success == True,
        LoginAttempt.timestamp >= last_24h
    ).count()

    today_d = now_dt.date()
    day_dates = [(today_d - timedelta(days=offset)) for offset in range(6, -1, -1)]
    day_labels = [d.strftime('%a %d') for d in day_dates]
    day_idx = {d: idx for idx, d in enumerate(day_dates)}
    chart_success = [0] * 7
    chart_failed = [0] * 7
    last_7d = now_dt - timedelta(days=7)
    for attempt in LoginAttempt.query.filter(LoginAttempt.timestamp >= last_7d).all():
        if attempt.timestamp:
            idx = day_idx.get(attempt.timestamp.date())
            if idx is not None:
                if attempt.success:
                    chart_success[idx] += 1
                else:
                    chart_failed[idx] += 1

    login_chart_data = {
        'labels': day_labels,
        'success': chart_success,
        'failed': chart_failed,
        'total_success': total_logins,
        'total_failed': total_failed,
    }
    
    return render_template('login_activity.html',
                          login_attempts=login_attempts,
                          total_logins=total_logins,
                          total_failed=total_failed,
                          unique_users=unique_users,
                          logins_24h=logins_24h,
                          search_query=search_query,
                          status_filter=status_filter,
                          login_chart_data=login_chart_data)

def recreate_tables():
    """Drop and recreate all tables."""
    db.drop_all()
    db.create_all()
    print("All tables recreated.")

def ensure_user_profile_columns():
    """Add newly introduced profile columns on existing databases safely."""
    required_columns = {
        'department': 'VARCHAR(100)',
        'section': 'VARCHAR(20)',
        'batch': 'VARCHAR(20)',
        'emp_id': 'VARCHAR(50)'
    }

    with db.engine.begin() as conn:
        backend = db.engine.url.get_backend_name()
        if backend == 'sqlite':
            existing = {
                row[1] for row in conn.execute(text('PRAGMA table_info("user")')).fetchall()
            }
            for col_name, col_type in required_columns.items():
                if col_name not in existing:
                    conn.execute(text(f'ALTER TABLE "user" ADD COLUMN {col_name} {col_type}'))
        else:
            for col_name, col_type in required_columns.items():
                conn.execute(text(f'ALTER TABLE "user" ADD COLUMN IF NOT EXISTS {col_name} {col_type}'))


def ensure_project_proposal_columns():
    """Add newly introduced project proposal columns on existing databases safely."""
    required_columns = {
        'updated_at': 'DATETIME',
        'file_attachment': 'VARCHAR(300)',
        'group_id': 'INTEGER',
        'coordinator_id': 'INTEGER'
    }

    with db.engine.begin() as conn:
        backend = db.engine.url.get_backend_name()
        if backend == 'sqlite':
            existing = {
                row[1] for row in conn.execute(text('PRAGMA table_info("project_proposal")')).fetchall()
            }
            for col_name, col_type in required_columns.items():
                if col_name not in existing:
                    conn.execute(text(f'ALTER TABLE "project_proposal" ADD COLUMN {col_name} {col_type}'))
        else:
            for col_name, col_type in required_columns.items():
                pg_col_type = 'TIMESTAMP' if col_type == 'DATETIME' else col_type
                conn.execute(text(f'ALTER TABLE "project_proposal" ADD COLUMN IF NOT EXISTS {col_name} {pg_col_type}'))


def ensure_assigned_work_columns():
    """Add newly introduced assigned work columns on existing databases safely."""
    required_columns = {
        'file_attachment': 'VARCHAR(300)',
        'due_time': 'VARCHAR(8)'
    }

    with db.engine.begin() as conn:
        backend = db.engine.url.get_backend_name()
        if backend == 'sqlite':
            existing = {
                row[1] for row in conn.execute(text('PRAGMA table_info("assigned_work")')).fetchall()
            }
            for col_name, col_type in required_columns.items():
                if col_name not in existing:
                    conn.execute(text(f'ALTER TABLE "assigned_work" ADD COLUMN {col_name} {col_type}'))
        else:
            for col_name, col_type in required_columns.items():
                conn.execute(text(f'ALTER TABLE "assigned_work" ADD COLUMN IF NOT EXISTS {col_name} {col_type}'))

# Database initialization — always runs on startup to ensure tables exist
with app.app_context():
    try:
        _db_uri = app.config.get('SQLALCHEMY_DATABASE_URI', 'NOT SET')
        print(f"[STARTUP] Database URI: {_db_uri[:40]}...", flush=True)
        print(f"[STARTUP] DATABASE_URL env: {'SET' if os.environ.get('DATABASE_URL') else 'NOT SET'}", flush=True)
        db.create_all()
        ensure_user_profile_columns()
        ensure_project_proposal_columns()
        ensure_assigned_work_columns()
        print("[STARTUP] Database tables created/verified.", flush=True)
        # Seed or sync canonical admin user (default: admin@example.com / admin123)
        _admin_email = _get_configured_admin_email()
        _admin_pw = os.environ.get('ADMIN_PASSWORD') or 'admin123'
        admin = User.query.filter(db.func.lower(User.email) == _admin_email).first()
        if not admin:
            admin = User(email=_admin_email, first_name='Admin', last_name='User', role='admin')
            admin.set_password(_admin_pw)
            db.session.add(admin)
            db.session.commit()
            print(f"[STARTUP] Admin user created: {_admin_email}", flush=True)
        elif os.environ.get('ADMIN_PASSWORD'):
            # Update admin password to match env variable
            admin.set_password(_admin_pw)
            admin.role = 'admin'
            db.session.commit()
            print(f"[STARTUP] Admin password updated: {_admin_email}", flush=True)
        else:
            print(f"[STARTUP] Admin user exists: {_admin_email}", flush=True)
    except Exception as e:
        print(f"[STARTUP ERROR] {e}", flush=True)
        import traceback
        traceback.print_exc()

# Admin route for data integrity check
@app.route('/admin/check-data-integrity')
@login_required
def check_data_integrity():
    if current_user.role != 'admin':
        flash('Access denied.', 'danger')
        return redirect(url_for('index'))
    
    try:
        issues = verify_data_integrity()
        
        if not issues:
            return jsonify({
                'status': 'healthy',
                'message': 'All data integrity checks passed!',
                'total_issues': 0,
                'issues': []
            })
        else:
            return jsonify({
                'status': 'issues_found',
                'message': f'Found {len(issues)} data integrity issues',
                'total_issues': len(issues),
                'issues': issues
            })
    except Exception as e:
        logger.error(f"Error checking data integrity: {str(e)}")
        return jsonify({
            'status': 'error',
            'message': f'Error checking integrity: {str(e)}',
            'total_issues': 0,
            'issues': []
        }), 500

if __name__ == '__main__':
    with app.app_context():
        try:
            # Try to query the User model to check if all columns exist
            User.query.first()
            print("Database tables exist with current schema.")
            
            # Check if the Viva table has the correct schema
            try:
                Viva.query.order_by(Viva.scheduled_date, Viva.scheduled_time).first()
            except Exception as e:
                if "no such column: viva.scheduled_time" in str(e):
                    fix_viva_table()
            
            # Check if the group_member table exists - if not, recreate all tables
            inspector = inspect(db.engine)
            if 'group_member' not in inspector.get_table_names():
                print("Missing group_member table. Recreating all tables...")
                recreate_tables()
            else:
                # Only check if admin user exists if we didn't recreate tables
                _admin_email = os.environ.get('ADMIN_EMAIL', 'admin@example.com')
                admin = User.query.filter_by(email=_admin_email).first()
                if not admin:
                    try:
                        _admin_pw = os.environ.get('ADMIN_PASSWORD', 'admin123')
                        admin = User(email=_admin_email, first_name='Admin', last_name='User', role='admin')
                        admin.set_password(_admin_pw)
                        db.session.add(admin)
                        db.session.commit()
                        print(f"Admin user created: {_admin_email}")
                    except Exception as e:
                        db.session.rollback()
                        print(f"Error creating admin user: {str(e)}")
            
        except Exception as e:
            # If there's an error (like missing columns), drop and recreate all tables
            print(f"Error initializing database: {str(e)}")
            recreate_tables()

    debug = os.environ.get('FLASK_ENV') == 'development'
    socketio.run(app, host='0.0.0.0', port=5000, debug=debug)
    
# Register blueprints (must be after db/User definition to avoid circular imports)
# On Vercel, this must run at module level, not just in __main__
try:
    # Temporarily disabled due to circular import - will fix
    # from project_routes import project_bp
    # app.register_blueprint(project_bp, url_prefix='/projects')
    pass
except Exception as e:
    print(f"Error registering blueprint: {e}")