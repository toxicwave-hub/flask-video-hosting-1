"""
极简视频托管网站 - Flask 后端
支持 Cloudflare R2 对象存储
"""
import os
import sqlite3
import uuid
import boto3
from datetime import datetime
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, flash, session, send_from_directory, jsonify
from botocore.exceptions import ClientError

# --- 配置项 (从环境变量读取) ---
app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'default_secret_key_please_change')
app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024  # 500MB max upload

# R2 配置
R2_ACCESS_KEY_ID = os.environ.get('R2_ACCESS_KEY_ID')
R2_SECRET_ACCESS_KEY = os.environ.get('R2_SECRET_ACCESS_KEY')
R2_ENDPOINT_URL = os.environ.get('R2_ENDPOINT_URL') # e.g., https://<ACCOUNT_ID>.r2.cloudflarestorage.com
R2_BUCKET_NAME = os.environ.get('R2_BUCKET_NAME')
R2_PUBLIC_URL = os.environ.get('R2_PUBLIC_URL') # e.g., https://pub-<ID>.r2.dev

# 管理员密码
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', '8888')

# 允许的视频格式
ALLOWED_VIDEO_EXTENSIONS = {'mp4', 'mov', 'webm'}
ALLOWED_IMAGE_EXTENSIONS = {'jpg', 'jpeg', 'png', 'gif', 'webp'}

# --- R2 客户端初始化 ---
s3_client = None
if R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY and R2_ENDPOINT_URL:
    try:
        s3_client = boto3.client(
            's3',
            aws_access_key_id=R2_ACCESS_KEY_ID,
            aws_secret_access_key=R2_SECRET_ACCESS_KEY,
            endpoint_url=R2_ENDPOINT_URL
        )
    except Exception as e:
        print(f"R2 Client Initialization Error: {e}")

# --- 辅助函数：R2 操作 ---
def upload_to_r2(file_stream, object_name, content_type):
    """上传文件流到 R2"""
    if not s3_client:
        print("R2 client not initialized.")
        return False
    try:
        s3_client.upload_fileobj(
            file_stream,
            R2_BUCKET_NAME,
            object_name,
            ExtraArgs={'ContentType': content_type}
        )
        return True
    except ClientError as e:
        print(f"R2 Upload Error: {e}")
        return False

def delete_from_r2(object_name):
    """从 R2 删除文件"""
    if not s3_client:
        print("R2 client not initialized.")
        return False
    try:
        s3_client.delete_object(Bucket=R2_BUCKET_NAME, Key=object_name)
        return True
    except ClientError as e:
        print(f"R2 Delete Error: {e}")
        return False

# --- 辅助函数：数据库操作 ---
def get_db():
    """获取数据库连接"""
    # 在云环境中，SQLite 文件通常放在应用根目录
    db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'videos.db')
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    """初始化数据库"""
    conn = get_db()
    try:
        # 尝试创建表
        conn.execute('''
            CREATE TABLE IF NOT EXISTS videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                video_key TEXT NOT NULL,       -- R2 上的视频文件 Key
                original_name TEXT NOT NULL,
                title TEXT,
                thumbnail_key TEXT,    -- R2 上的封面文件 Key
                upload_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.commit()
    except sqlite3.OperationalError:
        # 如果表已存在，检查并添加新列（如果需要）
        cursor = conn.execute("PRAGMA table_info(videos)")
        columns = [col[1] for col in cursor.fetchall()]
        if 'video_key' not in columns:
            # 这是一个从旧版本升级的复杂情况，为简化，我们假设新部署使用新表结构
            # 实际生产环境需要更复杂的迁移脚本
            pass 
    finally:
        conn.close()

def allowed_video(filename):
    """检查视频文件扩展名是否允许"""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_VIDEO_EXTENSIONS

def allowed_image(filename):
    """检查图片文件扩展名是否允许"""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_IMAGE_EXTENSIONS

def login_required(f):
    """管理员登录验证装饰器"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('admin_logged_in'):
            return redirect(url_for('admin_login'))
        return f(*args, **kwargs)
    return decorated_function

# --- 路由 ---

@app.context_processor
def inject_global_vars():
    """注入全局变量，用于在模板中构建 R2 URL"""
    return dict(R2_PUBLIC_URL=R2_PUBLIC_URL)

@app.route('/')
def index():
    """首页 - 展示视频列表"""
    conn = get_db()
    videos = conn.execute('SELECT * FROM videos ORDER BY upload_time DESC').fetchall()
    conn.close()
    return render_template('index.html', videos=videos)

@app.route('/play/<int:video_id>')
def play_video(video_id):
    """视频播放页面"""
    conn = get_db()
    video = conn.execute('SELECT * FROM videos WHERE id = ?', (video_id,)).fetchone()
    conn.close()
    if video is None:
        flash('视频不存在')
        return redirect(url_for('index'))
    return render_template('play.html', video=video)

@app.route('/admin', methods=['GET', 'POST'])
def admin_login():
    """管理员登录页面"""
    if session.get('admin_logged_in'):
        return redirect(url_for('admin_dashboard'))
    
    if request.method == 'POST':
        password = request.form.get('password', '')
        if password == ADMIN_PASSWORD:
            session['admin_logged_in'] = True
            return redirect(url_for('admin_dashboard'))
        else:
            flash('密码错误')
    
    return render_template('admin_login.html')

@app.route('/admin/dashboard')
@login_required
def admin_dashboard():
    """管理员仪表盘"""
    conn = get_db()
    videos = conn.execute('SELECT * FROM videos ORDER BY upload_time DESC').fetchall()
    conn.close()
    return render_template('admin.html', videos=videos)

@app.route('/admin/upload', methods=['POST'])
@login_required
def upload_video():
    """上传视频到 R2"""
    if not s3_client:
        flash('R2 存储服务未配置或连接失败，请检查环境变量。')
        return redirect(url_for('admin_dashboard'))

    if 'video' not in request.files:
        flash('没有选择视频文件')
        return redirect(url_for('admin_dashboard'))
    
    video_file = request.files['video']
    if video_file.filename == '':
        flash('没有选择视频文件')
        return redirect(url_for('admin_dashboard'))
    
    if video_file and allowed_video(video_file.filename):
        unique_id = uuid.uuid4().hex
        video_ext = video_file.filename.rsplit('.', 1)[1].lower()
        video_key = f"videos/{unique_id}.{video_ext}"
        
        # 上传视频文件到 R2
        if not upload_to_r2(video_file.stream, video_key, video_file.content_type):
            flash('视频文件上传到 R2 失败。')
            return redirect(url_for('admin_dashboard'))
        
        # 获取标题
        title = request.form.get('title', '') or video_file.filename.rsplit('.', 1)[0]
        
        # 处理封面
        thumbnail_key = None
        if 'thumbnail' in request.files:
            thumb_file = request.files['thumbnail']
            if thumb_file.filename != '' and allowed_image(thumb_file.filename):
                thumb_ext = thumb_file.filename.rsplit('.', 1)[1].lower()
                thumbnail_key = f"thumbnails/{unique_id}.{thumb_ext}"
                
                # 上传封面文件到 R2
                if not upload_to_r2(thumb_file.stream, thumbnail_key, thumb_file.content_type):
                    flash('封面文件上传到 R2 失败，但视频已上传。')
                    thumbnail_key = None # 即使上传失败，也继续保存视频记录
        
        # 保存到数据库
        conn = get_db()
        conn.execute(
            'INSERT INTO videos (video_key, original_name, title, thumbnail_key) VALUES (?, ?, ?, ?)',
            (video_key, video_file.filename, title, thumbnail_key)
        )
        conn.commit()
        conn.close()
        
        flash('视频上传成功！')
    else:
        flash('不支持的文件格式，请上传 mp4, mov 或 webm 格式')
    
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/delete/<int:video_id>', methods=['POST'])
@login_required
def delete_video(video_id):
    """删除视频（从 R2 和数据库）"""
    conn = get_db()
    video = conn.execute('SELECT * FROM videos WHERE id = ?', (video_id,)).fetchone()
    
    if video:
        # 从 R2 删除视频文件
        delete_from_r2(video['video_key'])
        
        # 从 R2 删除封面文件
        if video['thumbnail_key']:
            delete_from_r2(video['thumbnail_key'])
        
        # 删除数据库记录
        conn.execute('DELETE FROM videos WHERE id = ?', (video_id,))
        conn.commit()
        flash('视频已删除')
    
    conn.close()
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/logout')
def admin_logout():
    """管理员登出"""
    session.pop('admin_logged_in', None)
    return redirect(url_for('index'))

# 初始化数据库
init_db()

# 兼容 Gunicorn 的入口
if __name__ == '__main__':
    # 仅在本地开发环境使用
    app.run(host='0.0.0.0', port=5000, debug=True)
