import time
from datetime import datetime
import RPi.GPIO as GPIO
import board
import serial
import adafruit_dht
import adafruit_fingerprint
from flask import Flask, render_template, jsonify
from flask_socketio import SocketIO
from flask_sqlalchemy import SQLAlchemy
from RPLCD.i2c import CharLCD

# ================= 1. CẤU HÌNH SERVER & DATABASE (SQLITE) =================
app = Flask(__name__)
# Dùng threading mặc định để tương thích hoàn toàn với Python 3.13
socketio = SocketIO(app, async_mode='threading', cors_allowed_origins="*")

# Database tự sinh ra file smarthome.db, không cần user/password
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///smarthome.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db = SQLAlchemy(app)

# ================= 2. THIẾT KẾ BẢNG DATABASE =================
class FingerprintLog(db.Model):
    __tablename__ = 'fingerprint_logs'
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.now)
    finger_id = db.Column(db.Integer, nullable=True) 
    status = db.Column(db.String(20))                
    message = db.Column(db.String(255))              

with app.app_context():
    db.create_all()

# ================= 3. KHỞI TẠO PHẦN CỨNG =================
BTN1_PIN, BTN2_PIN = 5, 6
RELAY1_PIN, RELAY2_PIN, RELAY3_PIN, RELAY4_PIN = 22, 23, 24, 25
PIR_PIN, MQ2_PIN, SERVO_PIN = 17, 27, 18
DHT_PIN = board.D4 

relay_states = {1: False, 2: False, 3: False, 4: False}
enroll_mode = False
door_open = False

GPIO.setmode(GPIO.BCM)
GPIO.setwarnings(False)

# Setup Relay (Kích mức Cao / High-Level Trigger)
relays = [RELAY1_PIN, RELAY2_PIN, RELAY3_PIN, RELAY4_PIN]
for pin in relays: 
    GPIO.setup(pin, GPIO.OUT, initial=GPIO.LOW)

# Setup Nút bấm & Cảm biến
GPIO.setup(BTN1_PIN, GPIO.IN, pull_up_down=GPIO.PUD_UP)
GPIO.setup(BTN2_PIN, GPIO.IN, pull_up_down=GPIO.PUD_UP)
GPIO.setup(PIR_PIN, GPIO.IN)
GPIO.setup(MQ2_PIN, GPIO.IN)

# Setup Servo
GPIO.setup(SERVO_PIN, GPIO.OUT)
servo_pwm = GPIO.PWM(SERVO_PIN, 50)
servo_pwm.start(0)

# Setup LCD I2C (Mặc định địa chỉ 0x27)
try: 
    lcd = CharLCD('PCF8574', 0x27, port=1, cols=16, rows=2)
    lcd.clear()
except Exception as e: 
    print(f"Cảnh báo LCD: {e}")
    lcd = None

# Setup DHT11
try: 
    dht_device = adafruit_dht.DHT11(DHT_PIN)
except Exception as e: 
    print(f"Cảnh báo DHT11: {e}")
    dht_device = None

# Setup Cảm biến Vân tay
try:
    uart = serial.Serial("/dev/serial0", baudrate=57600, timeout=1)
    finger = adafruit_fingerprint.Adafruit_Fingerprint(uart)
except Exception as e: 
    print(f"Cảnh báo Vân tay: {e}")
    finger = None


# ================= 4. CÁC HÀM TIỆN ÍCH =================
def log_fingerprint(finger_id, status, message):
    try:
        with app.app_context():
            new_log = FingerprintLog(finger_id=finger_id, status=status, message=message)
            db.session.add(new_log)
            db.session.commit()
    except Exception as e:
        print(f"Lỗi ghi DB: {e}")

def set_relay(relay_num, state):
    pin = relays[relay_num - 1]
    GPIO.output(pin, GPIO.HIGH if state else GPIO.LOW)
    relay_states[relay_num] = state
    socketio.emit('sync_relay', {'relay': relay_num, 'state': state})

def move_servo(angle):
    servo_pwm.ChangeDutyCycle(2 + (angle / 18))
    time.sleep(0.5)
    servo_pwm.ChangeDutyCycle(0)


# ================= 5. LUỒNG XỬ LÝ VÂN TAY =================
def enroll_fingerprint():
    global enroll_mode
    location = 1
    while finger.read_templates() == adafruit_fingerprint.OK:
        if location not in finger.templates: break
        location += 1

    socketio.emit('log_message', f"Đang đăng ký ID #{location}. Hãy đặt tay vào...")
    while finger.get_image() != adafruit_fingerprint.OK: time.sleep(0.1)
    finger.image_2_tz(1)
    
    socketio.emit('log_message', "Bỏ tay ra và đặt lại lần 2...")
    time.sleep(1)
    while finger.get_image() != adafruit_fingerprint.NOFINGER: time.sleep(0.1)
    while finger.get_image() != adafruit_fingerprint.OK: time.sleep(0.1)
    finger.image_2_tz(2)

    if finger.create_model() == adafruit_fingerprint.OK and finger.store_model(location) == adafruit_fingerprint.OK:
        socketio.emit('log_message', f"THÀNH CÔNG! Đã lưu ID #{location}")
        log_fingerprint(location, "ENROLLED", "Đã thêm vân tay mới")
    else:
        socketio.emit('log_message', "LỖI: Không thể lưu vân tay.")
        log_fingerprint(None, "FAILED", "Thêm vân tay mới thất bại")
    enroll_mode = False

def fingerprint_loop():
    global door_open
    while True:
        if not finger:
            time.sleep(5); continue
        
        if enroll_mode:
            enroll_fingerprint(); continue

        if finger.get_image() == adafruit_fingerprint.OK:
            if finger.image_2_tz(1) == adafruit_fingerprint.OK:
                if finger.finger_search() == adafruit_fingerprint.OK:
                    fid = finger.finger_id
                    socketio.emit('log_message', f"Mở cửa! Xin chào ID #{fid}")
                    log_fingerprint(fid, "SUCCESS", "Chủ nhà đã mở cửa")
                    
                    door_open = True
                    socketio.emit('update_sensors', {'door': "MỞ CỬA"})
                    move_servo(90)
                    time.sleep(5) # Giữ cửa mở 5 giây
                    move_servo(0)
                    door_open = False
                    socketio.emit('update_sensors', {'door': "ĐÓNG KÍN"})
                else:
                    socketio.emit('log_message', "Vân tay lạ! Từ chối.")
                    log_fingerprint(None, "FAILED", "Phát hiện vân tay lạ")
        time.sleep(0.2)

# ================= 6. LUỒNG CẢM BIẾN, RELAY & LCD =================
def button_pir_loop():
    btn1_prev, btn2_prev, pir_prev = GPIO.HIGH, GPIO.HIGH, GPIO.LOW
    while True:
        btn1_curr = GPIO.input(BTN1_PIN)
        if btn1_curr == GPIO.LOW and btn1_prev == GPIO.HIGH:
            set_relay(1, not relay_states[1]); time.sleep(0.3)
            
        btn2_curr = GPIO.input(BTN2_PIN)
        if btn2_curr == GPIO.LOW and btn2_prev == GPIO.HIGH:
            set_relay(2, not relay_states[2]); time.sleep(0.3)

        pir_curr = GPIO.input(PIR_PIN)
        if pir_curr == GPIO.HIGH and pir_prev == GPIO.LOW:
            set_relay(4, True)
        elif pir_curr == GPIO.LOW and pir_prev == GPIO.HIGH:
            set_relay(4, False)

        btn1_prev, btn2_prev, pir_prev = btn1_curr, btn2_curr, pir_curr
        time.sleep(0.05)

def sensor_lcd_loop():
    global door_open
    while True:
        try:
            # Xử lý Khí Gas
            gas_alert = not GPIO.input(MQ2_PIN)
            if gas_alert and not relay_states[3]: set_relay(3, True)
            elif not gas_alert and relay_states[3]: set_relay(3, False)

            # Xử lý Nhiệt độ/Độ ẩm
            temp, hum = "N/A", "N/A"
            if dht_device:
                try: 
                    temp = dht_device.temperature
                    hum = dht_device.humidity
                except: pass

            # HIỂN THỊ LÊN MÀN HÌNH LCD
            if lcd:
                try:
                    lcd.clear()
                    # Dòng 1: In Nhiệt độ và Độ ẩm
                    lcd.cursor_pos = (0, 0)
                    lcd.write_string(f"T:{temp}C H:{hum}%")
                    
                    # Dòng 2: Cảnh báo Gas hoặc Trạng thái Cửa
                    lcd.cursor_pos = (1, 0)
                    if gas_alert:
                        lcd.write_string("GAS: NGUY HIEM!")
                    else:
                        lcd.write_string(f"Cua: {'MO' if door_open else 'DONG'}")
                except Exception as e:
                    print(f"Lỗi hiển thị LCD: {e}")

            # Gửi thông số lên Web
            socketio.emit('update_sensors', {
                'temp': temp if temp is not None else "N/A", 
                'hum': hum if hum is not None else "N/A",
                'gas': "NGUY HIỂM" if gas_alert else "AN TOÀN",
                'door': "MỞ CỬA" if door_open else "ĐÓNG KÍN"
            })
            
        except Exception as e:
            print(f"Lỗi Sensor Loop: {e}")
            
        time.sleep(2)


# ================= 7. FLASK ROUTES VÀ WEB SOCKET =================
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/fingerprint_logs')
def get_fingerprint_logs():
    logs = FingerprintLog.query.order_by(FingerprintLog.timestamp.desc()).limit(30).all()
    result = []
    for log in logs:
        result.append({
            "time": log.timestamp.strftime("%H:%M:%S %d/%m/%Y"),
            "finger_id": log.finger_id if log.finger_id else "Người lạ",
            "status": log.status,
            "message": log.message
        })
    return jsonify(result)

@socketio.on('toggle_relay')
def handle_toggle(data):
    set_relay(int(data['relay']), data['state'])

@socketio.on('start_enroll')
def handle_enroll():
    global enroll_mode
    enroll_mode = True
    socketio.emit('log_message', "Đã bật Thêm Vân Tay. Vui lòng đặt tay vào cảm biến.")

# ================= 8. CHẠY HỆ THỐNG CHÍNH =================
if __name__ == '__main__':
    print("Khởi động Hệ thống SmartHome cùng SQLite và LCD...")
    
    # Khởi chạy các luồng ngầm an toàn bằng SocketIO Threading
    socketio.start_background_task(button_pir_loop)
    socketio.start_background_task(sensor_lcd_loop)
    socketio.start_background_task(fingerprint_loop)
    
    try:
        # allow_unsafe_werkzeug=True để tương thích với chế độ threading trong môi trường dev
        socketio.run(app, host='0.0.0.0', port=5000, allow_unsafe_werkzeug=True)
    except KeyboardInterrupt:
        pass
    finally:
        GPIO.cleanup()