from flask import Flask, render_template, request, redirect, url_for, session, flash, send_from_directory, jsonify
from flask_socketio import SocketIO, emit, join_room, leave_room
from datetime import datetime
import sqlite3
import os
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
import uuid

app = Flask(__name__)
app.secret_key = "dogmeet_secret_key"
socketio = SocketIO(app, cors_allowed_origins="*")

# НАСТРОЙКИ
app.config['UPLOAD_FOLDER'] = 'static/uploads'
app.config['MAX_CONTENT_LENGTH'] = 2 * 1024 * 1024  # 2MB
app.config['ALLOWED_EXTENSIONS'] = {'png', 'jpg', 'jpeg', 'gif'}
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in app.config['ALLOWED_EXTENSIONS']

# БАЗА ДАННЫХ
def get_db():
    conn = sqlite3.connect("database.db")
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT, 
            name TEXT, 
            dog_name TEXT, 
            city TEXT, 
            breed TEXT, 
            email TEXT UNIQUE, 
            password TEXT, 
            avatar TEXT DEFAULT 'default_avatar.png'
        )
    """)
    
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS friend_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, 
            from_user_id INTEGER, 
            to_user_id INTEGER, 
            status TEXT DEFAULT 'pending', 
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    
    # НОВАЯ ТАБЛИЦА ДЛЯ СООБЩЕНИЙ
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER NOT NULL,
            receiver_id INTEGER NOT NULL,
            message TEXT NOT NULL,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_read BOOLEAN DEFAULT 0
        )
    """)
    
    # Индекс для быстрого поиска сообщений
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_messages_users ON messages(sender_id, receiver_id, timestamp)")
    
    conn.commit()
    conn.close()
    print("БАЗА ДАННЫХ ГОТОВА (с чатами)")

# ПОИСК ПОЛЬЗОВАТЕЛЕЙ (простой вариант)
def search_users(query, user_id):
    if not query:
        return []
    
    conn = get_db()
    search_term = f"%{query}%"
    
    results = conn.execute("""
        SELECT * FROM users 
        WHERE (name LIKE ? OR dog_name LIKE ? OR city LIKE ? OR breed LIKE ?)
        AND id != ?
    """, (search_term, search_term, search_term, search_term, user_id)).fetchall()
    
    conn.close()
    return results

# ПОЛУЧИТЬ РЕКОМЕНДАЦИИ (простой вариант)
def get_suggestions(user_id):
    conn = get_db()
    
    # 1. Получаем данные текущего пользователя
    user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    friends = get_friends(user_id)
    suggestions = []
    
    if user:
        # 2. Ищем людей из того же города
        city_users = conn.execute("""
            SELECT * FROM users 
            WHERE city = ? AND id != ?
            AND id NOT IN (
                SELECT from_user_id FROM friend_requests 
                WHERE to_user_id = ? AND status = 'accepted'
                UNION
                SELECT to_user_id FROM friend_requests 
                WHERE from_user_id = ? AND status = 'accepted'
            )   
            LIMIT 3                                       
        """, (user['city'], user_id, user_id, user_id)).fetchall()
        suggestions.extend(city_users)
        
        # 3. Если есть порода, ищем такую же
        if user['breed']:
            breed_users = conn.execute("""
                SELECT * FROM users 
                WHERE breed LIKE ? AND id != ? AND id NOT IN (SELECT id FROM users WHERE city = ?)
                AND id NOT IN (
                    SELECT from_user_id FROM friend_requests 
                    WHERE to_user_id = ? AND status = 'accepted'
                    UNION
                    SELECT to_user_id FROM friend_requests 
                    WHERE from_user_id = ? AND status = 'accepted' 
                )                      
                LIMIT 2                       
            """, (f"%{user['breed']}%", user_id, user['city'], user_id, user_id)).fetchall()
            suggestions.extend(breed_users)
    
    conn.close()
    
    # Убираем дубликаты и ограничиваем 5
    seen = set()
    unique = []
    for s in suggestions:
        if s['id'] not in seen:
            seen.add(s['id'])
            unique.append(s)
    
    return unique[:5]

# ПОЛУЧИТЬ ДРУЗЕЙ
def get_friends(user_id):
    conn = get_db()
    
    friends = conn.execute("""
        SELECT * FROM users 
        WHERE id IN (
            SELECT from_user_id FROM friend_requests 
            WHERE to_user_id = ? AND status = 'accepted'
            UNION
            SELECT to_user_id FROM friend_requests 
            WHERE from_user_id = ? AND status = 'accepted'
        )
    """, (user_id, user_id)).fetchall()
    
    conn.close()
    return friends

# ПОЛУЧИТЬ ЗАПРОСЫ
def get_pending_requests(user_id):
    conn = get_db()
    
    requests = conn.execute("""
        SELECT fr.*, u.name, u.dog_name, u.avatar 
        FROM friend_requests fr
        JOIN users u ON fr.from_user_id = u.id
        WHERE fr.to_user_id = ? AND fr.status = 'pending'
    """, (user_id,)).fetchall()

    conn.close()
    return requests

# ПОЛУЧИТЬ ВСЕ СООБЩЕНИЯ С ДРУГОМ
def get_messages_with_friend(user_id, friend_id):
    conn = get_db()
    
    messages = conn.execute("""
        SELECT m.*, u.name as sender_name, u.dog_name as sender_dog_name, u.avatar as sender_avatar
        FROM messages m
        JOIN users u ON m.sender_id = u.id
        WHERE (m.sender_id = ? AND m.receiver_id = ?) OR (m.sender_id = ? AND m.receiver_id = ?)
        ORDER BY m.timestamp ASC
    """, (user_id, friend_id, friend_id, user_id)).fetchall()
    
    # Помечаем сообщения как прочитанные
    conn.execute("""
        UPDATE messages SET is_read = 1 
        WHERE receiver_id = ? AND sender_id = ? AND is_read = 0
    """, (user_id, friend_id))
    
    conn.commit()
    conn.close()
    return messages

# ПОЛУЧИТЬ ПОСЛЕДНИЕ СООБЩЕНИЯ С ДРУЗЬЯМИ (для списка чатов)
def get_last_messages(user_id):
    conn = get_db()
    
    # Сначала получаем всех друзей
    friends = get_friends(user_id)
    
    last_messages = []
    for friend in friends:
        # Получаем последнее сообщение в переписке
        last_msg = conn.execute("""
            SELECT m.*, u.name as sender_name
            FROM messages m
            JOIN users u ON m.sender_id = u.id
            WHERE (m.sender_id = ? AND m.receiver_id = ?) 
               OR (m.sender_id = ? AND m.receiver_id = ?)
            ORDER BY m.timestamp DESC
            LIMIT 1
        """, (user_id, friend['id'], friend['id'], user_id)).fetchone()
        
        # Количество непрочитанных сообщений от этого друга
        unread_count = conn.execute("""
            SELECT COUNT(*) as count FROM messages 
            WHERE receiver_id = ? AND sender_id = ? AND is_read = 0
        """, (user_id, friend['id'])).fetchone()['count']
        
        friend_dict = dict(friend)
        friend_dict['last_message'] = last_msg
        friend_dict['unread_count'] = unread_count
        last_messages.append(friend_dict)
    
    conn.close()
    return last_messages

# ОТПРАВИТЬ СООБЩЕНИЕ
def send_message(sender_id, receiver_id, message_text):
    if not message_text or len(message_text.strip()) == 0:
        return False
    
    conn = get_db()
    try:
        conn.execute("""
            INSERT INTO messages (sender_id, receiver_id, message) 
            VALUES (?, ?, ?)
        """, (sender_id, receiver_id, message_text.strip()))
        conn.commit()
        return True
    except Exception as e:
        print(f"Ошибка отправки сообщения: {e}")
        return False
    finally:
        conn.close()

# Глобальный словарь для онлайн пользователей
online_users = {}

@app.route("/api/online-users")
def get_online_users():
    """Получить список онлайн пользователей"""
    if "user_id" not in session:
        return jsonify({"error": "Не авторизован"}), 401
    
    user_friends = get_friends(session["user_id"])
    online_friends = []
    
    for friend in user_friends:
        if friend['id'] in online_users:
            online_friends.append({
                'id': friend['id'],
                'name': friend['name'],
                'dog_name': friend['dog_name'],
                'last_seen': online_users[friend['id']]
            })
    
    return jsonify({"online": online_friends})

# ========== МАРШРУТЫ ==========

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name = request.form.get("name")
        dog_name = request.form.get("dog_name")
        city = request.form.get("city")
        breed = request.form.get("breed")
        email = request.form.get("email")
        password = request.form.get("password")
        
        if not name or not dog_name or not city or not email or not password:
            flash("Заполните все поля!")
            return redirect(url_for("register"))
        
        hashed = generate_password_hash(password)
        conn = get_db()
        try:
            conn.execute("INSERT INTO users (name, dog_name, city, breed, email, password, avatar) " \
            "VALUES (?, ?, ?, ?, ?, ?, 'default_avatar.png')", (name, dog_name, city, breed, email, hashed))
            conn.commit()
            flash("Регистрация успешна!")
            return redirect(url_for("login"))
        except:
            flash("Этот email уже есть")
            return redirect(url_for("register"))
        finally:
            conn.close()
    
    return render_template("register.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email")
        password = request.form.get("password")
        
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        conn.close()
        
        if user and check_password_hash(user["password"], password):
            session["user_id"] = user["id"]
            session["user_name"] = user["name"]
            session["dog_name"] = user["dog_name"]
            flash("Вход выполнен успешно!")
            return redirect(url_for("home"))
        else:
            flash("Неверный email или пароль")
            return redirect(url_for("login"))
    
    return render_template("login.html")

# МАРШРУТЫ ДЛЯ ЧАТОВ (ВАЖНО: ПЕРЕД home())
@app.route("/chats")
def chats():
    if "user_id" not in session:
        return redirect(url_for("login"))
    
    # Получаем друзей с последними сообщениями
    try:
        friends_with_messages = get_last_messages(session["user_id"])
    except:
        # Если функция не определена, используем обычных друзей
        friends_with_messages = get_friends(session["user_id"])
        for friend in friends_with_messages:
            friend['last_message'] = None
            friend['unread_count'] = 0
    
    # Подсчитываем общее количество непрочитанных
    total_unread = sum(friend.get('unread_count', 0) for friend in friends_with_messages)
    session['unread_messages'] = total_unread
    
    return render_template("chats.html", 
                         friends=friends_with_messages,
                         total_unread=total_unread)

@app.route("/chat/<int:friend_id>", methods=["GET", "POST"])
def chat_with_friend(friend_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    
    # Проверяем, что пользователь действительно дружит с этим человеком
    conn = get_db()
    is_friend = conn.execute("""
        SELECT * FROM friend_requests 
        WHERE ((from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?))
        AND status = 'accepted'
    """, (session['user_id'], friend_id, friend_id, session['user_id'])).fetchone()
    
    if not is_friend:
        flash("Вы не можете писать этому пользователю")
        conn.close()
        return redirect(url_for("chats"))
    
    # Получаем информацию о друге
    friend = conn.execute("SELECT * FROM users WHERE id = ?", (friend_id,)).fetchone()
    
    # ОБРАБОТКА ОТПРАВКИ СООБЩЕНИЯ (POST)
    if request.method == "POST":
        message_text = request.form.get("message", "").strip()
        if message_text:
            conn.execute("""
                INSERT INTO messages (sender_id, receiver_id, message) 
                VALUES (?, ?, ?)
            """, (session['user_id'], friend_id, message_text))
            conn.commit()
            flash("Сообщение отправлено!")
    
    # Получаем все сообщения с этим другом
    messages = conn.execute("""
        SELECT m.*, u.name as sender_name, u.avatar as sender_avatar
        FROM messages m
        JOIN users u ON m.sender_id = u.id
        WHERE (m.sender_id = ? AND m.receiver_id = ?) OR (m.sender_id = ? AND m.receiver_id = ?)
        ORDER BY m.timestamp ASC
    """, (session['user_id'], friend_id, friend_id, session['user_id'])).fetchall()
    
    # Помечаем сообщения как прочитанные
    conn.execute("""
        UPDATE messages SET is_read = 1 
        WHERE receiver_id = ? AND sender_id = ? AND is_read = 0
    """, (session['user_id'], friend_id))
    
    conn.commit()
    conn.close()
    
    return render_template("chat.html", 
                         friend=friend, 
                         messages=messages,
                         user_id=session['user_id'])

@app.route("/home", methods=["GET", "POST"])
def home():
    if "user_id" not in session:
        return redirect(url_for("login"))
    
    results = []
    query = ""
    
    if request.method == "POST":
        query = request.form.get("search", "")
        if query:
            results = search_users(query, session["user_id"])
    
    # Получаем данные текущего пользователя
    conn = get_db()
    current_user = conn.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    user_city = current_user['city'] if current_user else ''
    user_breed = current_user['breed'] if current_user else ''
    
    # Получаем рекомендации
    suggestions = get_suggestions(session["user_id"])
    
    # Получаем остальные данные
    friends = get_friends(session["user_id"])
    requests = get_pending_requests(session["user_id"])
    conn.close()
    
    return render_template("home.html", 
                         suggestions=suggestions,
                         friends=friends,
                         pending_requests=requests,
                         search_results=results,
                         search_query=query,
                         user_name=session.get("user_name"),
                         dog_name=session.get("dog_name"),
                         user_city=user_city,
                         user_breed=user_breed)

@app.route("/add-friend/<int:to_user_id>")
def add_friend(to_user_id):
    if "user_id" not in session:
        flash("Сначала войдите")
        return redirect(url_for("login"))
    
    if session["user_id"] == to_user_id:
        flash("Нельзя добавить себя")
        return redirect(url_for("home"))
    
    conn = get_db()
    
    existing = conn.execute("SELECT * FROM friend_requests WHERE (from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?)",
                             (session["user_id"], to_user_id, to_user_id, session["user_id"])).fetchone()
    
    if existing:
        if existing["status"] == "pending":
            flash("Запрос уже отправлен")
        elif existing["status"] == "accepted":
            flash("Уже друзья")
        else:
            conn.execute("UPDATE friend_requests SET status = 'pending' WHERE id = ?", (existing["id"],))
            flash("Запрос отправлен повторно")
    else:
        conn.execute("INSERT INTO friend_requests (from_user_id, to_user_id, status) VALUES (?, ?, 'pending')", (session["user_id"], to_user_id))
        flash("Запрос в друзья отправлен!")
    
    conn.commit()
    conn.close()
    return redirect(url_for("home"))

@app.route("/accept-friend-request/<int:request_id>")
def accept_friend_request_page(request_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    
    conn = get_db()
    conn.execute("UPDATE friend_requests SET status = 'accepted' WHERE id = ? AND to_user_id = ?", (request_id, session["user_id"]))
    conn.commit()
    conn.close()
    
    flash("Запрос принят!")
    return redirect(url_for("friends_requests"))

@app.route("/reject-friend-request/<int:request_id>")
def reject_friend_request_page(request_id):
    if "user_id" not in session:
        return redirect(url_for("login"))
    
    conn = get_db()
    conn.execute("UPDATE friend_requests SET status = 'rejected' WHERE id = ? AND to_user_id = ?", (request_id, session["user_id"]))
    conn.commit()
    conn.close()
    
    flash("Запрос отклонен")
    return redirect(url_for("friends_requests"))

@app.route("/friends-requests")
def friends_requests():
    if "user_id" not in session:
        return redirect(url_for("login"))
    
    requests = get_pending_requests(session["user_id"])
    return render_template("friends_requests.html", pending_requests=requests)

@app.route("/profile")
def profile():
    if "user_id" not in session:
        return redirect(url_for("login"))
    
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    conn.close()
    return render_template("profile.html", user=user)

@app.route("/edit-profile", methods=["GET", "POST"])
def edit_profile():
    if "user_id" not in session:
        return redirect(url_for("login"))
    
    conn = get_db()
    
    if request.method == "POST":
        name = request.form.get("name")
        dog_name = request.form.get("dog_name")
        city = request.form.get("city")
        breed = request.form.get("breed")
        
        # ОБРАБОТКА АВАТАРА
        avatar_filename = None
        if 'avatar' in request.files:
            file = request.files['avatar']
            if file and file.filename != '' and allowed_file(file.filename):
                filename = secure_filename(file.filename)
                unique_name = f"avatar_{session['user_id']}_{uuid.uuid4().hex[:8]}_{filename}"
                file.save(os.path.join(app.config['UPLOAD_FOLDER'], unique_name))
                avatar_filename = unique_name
                
                old_user = conn.execute("SELECT avatar FROM users WHERE id = ?", (session["user_id"],)).fetchone()
                if old_user and old_user['avatar'] and old_user['avatar'] != 'default_avatar.png':
                    old_path = os.path.join(app.config['UPLOAD_FOLDER'], old_user['avatar'])
                    if os.path.exists(old_path):
                        try:
                            os.remove(old_path)
                        except:
                            pass
        
        if avatar_filename:
            conn.execute("UPDATE users SET name=?, dog_name=?, city=?, breed=?, avatar=? WHERE id=?", 
                        (name, dog_name, city, breed, avatar_filename, session["user_id"]))
        else:
            conn.execute("UPDATE users SET name=?, dog_name=?, city=?, breed=? WHERE id=?", 
                        (name, dog_name, city, breed, session["user_id"]))
        
        conn.commit()
        conn.close()
        
        session["user_name"] = name
        session["dog_name"] = dog_name
        
        flash("Профиль обновлен!")
        return redirect(url_for("profile"))
    
    user = conn.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    conn.close()
    
    if user and not user['avatar']:
        user = dict(user)
        user['avatar'] = 'default_avatar.png'
    
    return render_template("edit-profile.html", user=user)

@app.route("/map")
def map_page():
    if "user_id" not in session:
        return redirect(url_for("login"))
    flash("Карта скоро будет!")
    return redirect(url_for("home"))

@app.route("/logout")
def logout():
    session.clear()
    flash("Вы вышли")
    return redirect(url_for("index"))

@app.route('/uploads/<filename>')
def uploaded_file(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)

# API ДЛЯ АСИНХРОННОЙ ОТПРАВКИ СООБЩЕНИЙ (AJAX)
@app.route("/api/send-message", methods=["POST"])
def api_send_message():
    if "user_id" not in session:
        return jsonify({"success": False, "error": "Не авторизован"}), 401
    
    data = request.get_json()
    receiver_id = data.get("receiver_id")
    message_text = data.get("message", "").strip()
    
    if not receiver_id or not message_text:
        return jsonify({"success": False, "error": "Неверные данные"}), 400
    
    # Проверка дружбы
    conn = get_db()
    is_friend = conn.execute("""
        SELECT * FROM friend_requests 
        WHERE ((from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?))
        AND status = 'accepted'
    """, (session['user_id'], receiver_id, receiver_id, session['user_id'])).fetchone()
    conn.close()
    
    if not is_friend:
        return jsonify({"success": False, "error": "Пользователь не в друзьях"}), 403
    
    # Отправка сообщения
    if send_message(session['user_id'], receiver_id, message_text):
        return jsonify({"success": True})
    else:
        return jsonify({"success": False, "error": "Ошибка отправки"}), 500

# API ДЛЯ ПОЛУЧЕНИЯ НОВЫХ СООБЩЕНИЙ (AJAX)
@app.route("/api/get-new-messages/<int:friend_id>")
def get_new_messages(friend_id):
    if "user_id" not in session:
        return jsonify({"error": "Не авторизован"}), 401
    
    conn = get_db()
    messages = conn.execute("""
        SELECT m.*, u.name as sender_name, u.avatar as sender_avatar
        FROM messages m
        JOIN users u ON m.sender_id = u.id
        WHERE ((m.sender_id = ? AND m.receiver_id = ?) OR (m.sender_id = ? AND m.receiver_id = ?))
        AND m.timestamp > ?
        ORDER BY m.timestamp ASC
    """, (session['user_id'], friend_id, friend_id, session['user_id'], request.args.get('last_timestamp', ''))).fetchall()
    
    # Помечаем как прочитанные
    conn.execute("""
        UPDATE messages SET is_read = 1 
        WHERE receiver_id = ? AND sender_id = ? AND is_read = 0
    """, (session['user_id'], friend_id))
    conn.commit()
    
    conn.close()
    
    # Конвертируем в JSON-совместимый формат
    messages_list = []
    for msg in messages:
        messages_list.append({
            'id': msg['id'],
            'sender_id': msg['sender_id'],
            'receiver_id': msg['receiver_id'],
            'message': msg['message'],
            'timestamp': msg['timestamp'],
            'is_read': msg['is_read'],
            'sender_name': msg['sender_name'],
            'sender_avatar': msg['sender_avatar']
        })
    
    return jsonify({"messages": messages_list})

# ========== WEBSOCKET ОБРАБОТЧИКИ ==========

@socketio.on('connect')
def handle_connect():
    """Обработка подключения пользователя"""
    if 'user_id' in session:
        user_id = session['user_id']
        join_room(f"user_{user_id}")
        online_users[user_id] = datetime.now().isoformat()
        
        # Уведомляем друзей о том, что пользователь онлайн
        friends = get_friends(user_id)
        for friend in friends:
            emit('user_status', {
                'user_id': user_id,
                'status': 'online',
                'name': session.get('user_name', 'Пользователь')
            }, room=f"user_{friend['id']}")
        
        print(f"✅ Пользователь {user_id} подключился к чату")

@socketio.on('disconnect')
def handle_disconnect():
    """Обработка отключения пользователя"""
    if 'user_id' in session:
        user_id = session['user_id']
        
        # Удаляем из онлайн после 30 секунд (на случай переподключения)
        if user_id in online_users:
            del online_users[user_id]
        
        # Уведомляем друзей
        friends = get_friends(user_id)
        for friend in friends:
            emit('user_status', {
                'user_id': user_id,
                'status': 'offline',
                'name': session.get('user_name', 'Пользователь')
            }, room=f"user_{friend['id']}")
        
        print(f"❌ Пользователь {user_id} отключился от чата")

@socketio.on('typing')
def handle_typing(data):
    """Обработка события "печатает..." """
    receiver_id = data.get('receiver_id')
    is_typing = data.get('is_typing', False)
    
    emit('user_typing', {
        'user_id': session['user_id'],
        'is_typing': is_typing,
        'name': session.get('user_name')
    }, room=f"user_{receiver_id}")

@socketio.on('send_message')
def handle_send_message(data):
    """Обработка отправки сообщения через WebSocket"""
    if 'user_id' not in session:
        return
    
    receiver_id = data.get('receiver_id')
    message_text = data.get('message', '').strip()
    
    if not message_text or not receiver_id:
        return
    
    # Проверяем, что пользователи друзья
    conn = get_db()
    is_friend = conn.execute("""
        SELECT * FROM friend_requests 
        WHERE ((from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?))
        AND status = 'accepted'
    """, (session['user_id'], receiver_id, receiver_id, session['user_id'])).fetchone()
    
    if not is_friend:
        emit('error', {'message': 'Пользователь не в друзьях'})
        return
    
    # Сохраняем сообщение в БД
    conn.execute("""
        INSERT INTO messages (sender_id, receiver_id, message) 
        VALUES (?, ?, ?)
    """, (session['user_id'], receiver_id, message_text))
    conn.commit()
    
    # Получаем данные отправителя для сообщения
    sender = conn.execute("SELECT name, avatar FROM users WHERE id = ?", 
                         (session['user_id'],)).fetchone()
    conn.close()
    
    message_data = {
        'sender_id': session['user_id'],
        'receiver_id': receiver_id,
        'message': message_text,
        'timestamp': datetime.now().isoformat(),
        'sender_name': sender['name'],
        'sender_avatar': sender['avatar'] or 'default_avatar.png'
    }
    
    # Отправляем сообщение получателю
    emit('new_message', message_data, room=f"user_{receiver_id}")
    
    # Отправляем подтверждение отправителю
    emit('message_sent', {
        'status': 'success',
        'message_id': conn.lastrowid,
        'timestamp': message_data['timestamp']
    })
    
    print(f"💬 Сообщение от {session['user_id']} к {receiver_id}")

@socketio.on('read_message')
def handle_read_message(data):
    """Обработка прочтения сообщения"""
    message_id = data.get('message_id')
    sender_id = data.get('sender_id')
    
    conn = get_db()
    conn.execute("UPDATE messages SET is_read = 1 WHERE id = ?", (message_id,))
    conn.commit()
    conn.close()
    
    # Уведомляем отправителя, что сообщение прочитано
    emit('message_read', {
        'message_id': message_id,
        'reader_id': session['user_id']
    }, room=f"user_{sender_id}")

# ========== ЗАПУСК СЕРВЕРА ==========

if __name__ == "__main__":
    init_db()
    socketio.run(app, debug=True, port=5000, allow_unsafe_werkzeug=True)