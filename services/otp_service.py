import html
# services/otp_service.py

import random
import string
from flask import current_app
from flask_mail import Message
from db.extensions import mail, redis_client, db
from models.vendor import Vendor
from models.vendorAccount import VendorAccount
from services.hash_mail import send_template
import logging
from threading import Thread
from datetime import datetime

logger = logging.getLogger(__name__)


# CRITICAL: Async email sender function
def send_async_email(app, msg):
    """Send email asynchronously in background thread"""
    with app.app_context():
        try:
            mail.send(msg)
            app.logger.info("✅ Email sent successfully in background")
        except Exception as e:
            app.logger.error(f"❌ Failed to send email asynchronously: {str(e)}")


class OTPService:
    OTP_EXPIRY_SECONDS = 300  # 5 minutes
    VERIFICATION_EXPIRY_SECONDS = 1800  # 30 minutes
    
    @staticmethod
    def generate_otp(length=6):
        """Generate a random numeric OTP"""
        return ''.join(random.choices(string.digits, k=length))
    
    @staticmethod
    def send_otp(vendor_id, page_type):
        """
        Send OTP to vendor's email - OPTIMIZED FOR SPEED
        Returns immediately while email sends in background
        """
        start_time = datetime.now()
        
        try:
            # OPTIMIZED: Quick database query - only fetch needed fields
            vendor_data = db.session.query(
                Vendor.id,
                Vendor.cafe_name,
                Vendor.display_name,
                VendorAccount.email,
                VendorAccount.name
            ).join(VendorAccount, Vendor.account_id == VendorAccount.id)\
             .filter(Vendor.id == vendor_id)\
             .first()
        
            if not vendor_data:
                logger.error(f"❌ Vendor {vendor_id} not found")
                return {'success': False, 'message': 'Vendor not found'}
        
            if not vendor_data.email:
                logger.error(f"❌ Email not found for vendor {vendor_id}")
                return {'success': False, 'message': 'Vendor email not found in account'}
            
            vendor_email = vendor_data.email
            vendor_name = vendor_data.name or vendor_data.cafe_name or 'Vendor'
            cafe_name = (vendor_data.display_name or '').strip() or vendor_data.cafe_name or 'your cafe'
            
            # Generate OTP
            otp = OTPService.generate_otp()
            
            # Store OTP in Redis with 5-minute expiry
            redis_key = f'vendor_otp:{vendor_id}:{page_type}'
            redis_client.setex(redis_key, OTPService.OTP_EXPIRY_SECONDS, otp)
            
            # Prepare email
            page_name = "Bank Transfer" if page_type == "bank_transfer" else "Payout History"
            
            # Sent in the background so the API returns immediately.
            send_template("vendor.page_access_otp", [vendor_email], {
                "owner_name": vendor_name,
                "cafe_name": cafe_name,
                "page_name": page_name,
                "otp": otp,
                "expiry_minutes": OTPService.OTP_EXPIRY_SECONDS // 60,
            }, background=True)
            
            elapsed = (datetime.now() - start_time).total_seconds() * 1000
            logger.info(f"✅ OTP generated for vendor {vendor_id} ({vendor_email}) for {page_type} in {elapsed:.2f}ms")
            
            # Return immediately without waiting for email
            return {
                'success': True, 
                'message': 'OTP sent successfully to your registered email address'
            }
            
        except Exception as e:
            elapsed = (datetime.now() - start_time).total_seconds() * 1000
            logger.error(f"❌ Error sending OTP to vendor {vendor_id} (took {elapsed:.2f}ms): {str(e)}", exc_info=True)
            return {
                'success': False, 
                'message': 'Failed to send OTP. Please try again later.'
            }
    
    @staticmethod
    def verify_otp(vendor_id, page_type, provided_otp):
        """Verify the provided OTP - FAST"""
        start_time = datetime.now()
        
        try:
            redis_key = f'vendor_otp:{vendor_id}:{page_type}'
            stored_otp = redis_client.get(redis_key)
            
            if not stored_otp:
                logger.warning(f"⚠️  OTP not found or expired for vendor {vendor_id}, page {page_type}")
                return {'success': False, 'message': 'OTP expired or not found. Please request a new one.'}
            
            # Handle bytes vs string (if decode_responses is False)
            if isinstance(stored_otp, bytes):
                stored_otp = stored_otp.decode('utf-8')
            
            if provided_otp.strip() == stored_otp.strip():
                # OTP is correct - delete it and set verification flag
                redis_client.delete(redis_key)
                
                # Mark as verified for 30 minutes
                verification_key = f'vendor_verified:{vendor_id}:{page_type}'
                redis_client.setex(
                    verification_key, 
                    OTPService.VERIFICATION_EXPIRY_SECONDS, 
                    'verified'
                )
                
                elapsed = (datetime.now() - start_time).total_seconds() * 1000
                logger.info(f"✅ OTP verified for vendor {vendor_id} for {page_type} in {elapsed:.2f}ms")
                return {'success': True, 'message': 'OTP verified successfully'}
            else:
                elapsed = (datetime.now() - start_time).total_seconds() * 1000
                logger.warning(f"⚠️  Invalid OTP for vendor {vendor_id}, page {page_type} (took {elapsed:.2f}ms)")
                return {'success': False, 'message': 'Invalid OTP. Please try again.'}
                
        except Exception as e:
            elapsed = (datetime.now() - start_time).total_seconds() * 1000
            logger.error(f"❌ Error verifying OTP for vendor {vendor_id} (took {elapsed:.2f}ms): {str(e)}", exc_info=True)
            return {'success': False, 'message': 'OTP verification failed. Please try again.'}
    
    @staticmethod
    def is_verified(vendor_id, page_type):
        """
        Check if vendor is already verified - INSTANT
        Just checks Redis - no database query
        """
        try:
            verification_key = f'vendor_verified:{vendor_id}:{page_type}'
            is_verified = redis_client.exists(verification_key) > 0
            
            logger.debug(f"{'✅' if is_verified else '❌'} Verification check for vendor {vendor_id}, {page_type}: {is_verified}")
            return is_verified
            
        except Exception as e:
            logger.error(f"❌ Error checking verification for vendor {vendor_id}: {str(e)}")
            return False
    
    @staticmethod
    def clear_verification(vendor_id, page_type):
        """Clear verification status"""
        try:
            verification_key = f'vendor_verified:{vendor_id}:{page_type}'
            redis_client.delete(verification_key)
            logger.info(f"🗑️  Verification cleared for vendor {vendor_id}, page {page_type}")
            return True
        except Exception as e:
            logger.error(f"❌ Error clearing verification for vendor {vendor_id}: {str(e)}")
            return False
    
    @staticmethod
    def clear_all_verification(vendor_id):
        """Clear all verification status for a vendor (for logout)"""
        try:
            for page_type in ['bank_transfer', 'payout_history']:
                verification_key = f'vendor_verified:{vendor_id}:{page_type}'
                redis_client.delete(verification_key)
            
            logger.info(f"🗑️  All verification cleared for vendor {vendor_id}")
            return True
        except Exception as e:
            logger.error(f"❌ Error clearing all verification for vendor {vendor_id}: {str(e)}")
            return False
    
    @staticmethod
    def resend_otp(vendor_id, page_type):
        """Resend OTP"""
        try:
            # Delete existing OTP
            redis_key = f'vendor_otp:{vendor_id}:{page_type}'
            redis_client.delete(redis_key)
            
            # Send new OTP
            result = OTPService.send_otp(vendor_id, page_type)
            
            if result['success']:
                logger.info(f"🔄 OTP resent to vendor {vendor_id} for {page_type}")
                return {
                    'success': True,
                    'message': 'OTP resent successfully to your registered email address'
                }
            else:
                return result
                
        except Exception as e:
            logger.error(f"❌ Error resending OTP to vendor {vendor_id}: {str(e)}", exc_info=True)
            return {
                'success': False,
                'message': 'Failed to resend OTP. Please try again later.'
            }
