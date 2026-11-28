# services/services.py

import os
import re  # ✅ ADDED for PIN validation
import html
import base64
import json
from werkzeug.security import generate_password_hash
from werkzeug.utils import secure_filename
from flask import current_app, g
from services.seo_ping import ping_vendors
from models.vendor import Vendor
from models.document import Document
from models.contactInfo import ContactInfo
from models.physicalAddress import PhysicalAddress
from models.availableGame import AvailableGame
from models.console import Console 
from models.hardwareSpecification import HardwareSpecification
from models.maintenanceStatus import MaintenanceStatus
from models.priceAndCost import PriceAndCost
from models.additionalDetails import AdditionalDetails
from models.businessRegistration import BusinessRegistration
from models.timing import Timing
from models.amenity import Amenity
from models.openingDay import OpeningDay
from models.vendorDaySlotConfig import VendorDaySlotConfig
from models.vendorCredentials import VendorCredential
from models.passwordManager import PasswordManager
from models.vendorStatus import VendorStatus
from models.uploadedImage import Image
from models.slots import Slot
from models.game import Game
from models.vendorGame import VendorGame
from models.vendorAccount import VendorAccount
from models.vendorPin import VendorPin
from models.booking import Booking
from models.transaction import Transaction
from models.paymentMethod import PaymentMethod
from models.paymentVendorMap import PaymentVendorMap
from sqlalchemy import exists
from db.extensions import db, redis_client
from .utils import send_email, generate_credentials, generate_unique_vendor_pin
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
from google.oauth2 import service_account
import io
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from flask_mail import Message
from db.extensions import mail
from services.email_template import build_hfg_email_html

from sqlalchemy import case, func
from sqlalchemy import text

from sqlalchemy import and_
from sqlalchemy.orm import joinedload


class VendorService:

    PAYMENT_METHOD_ALIASES = {
        "pay_in_cafe": {"pay_in_cafe", "pay at cafe", "pay_at_cafe", "pay in cafe"},
        "hash_global_pass": {"hash_global_pass", "hash global pass", "hash", "hash pass"},
        "cafe_specific_pass": {"cafe_specific_pass", "cafe specific pass", "vendor pass"},
    }

    @staticmethod
    def _normalize_payment_method_name(method_name):
        if not method_name:
            return None
        cleaned = str(method_name).strip().lower().replace("-", " ").replace("_", " ")
        for key, aliases in VendorService.PAYMENT_METHOD_ALIASES.items():
            if cleaned == key.replace("_", " ") or cleaned in aliases:
                return key
        return None
    
    
    @staticmethod
    def safe_strptime(date_str, format_str):
        """Safely parse date string, handling None and invalid values"""
        if date_str is None or date_str == '':
           return None
    
        if not isinstance(date_str, str):
           current_app.logger.warning(f"Date string is not str type: {type(date_str)}")
           return None
    
        try:
           return datetime.strptime(date_str, format_str)
        except ValueError as e:
            current_app.logger.error(f"Error parsing date '{date_str}' with format '{format_str}': {e}")
            return None
        except Exception as e:
            current_app.logger.error(f"Unexpected error parsing date '{date_str}': {e}")
            return None
        
    @staticmethod
    def onboard_vendor(data, files, *, commit=True):
        current_app.logger.debug("Onboard Vendor Started.")
        current_app.logger.debug("Preparing vendor account and inventory")
    
        try:
           vendor_account = None
           contact_payload = data.get("contact_info", {}) or {}
           vendor_account_email = (data.get("vendor_account_email") or contact_payload.get("email") or "").strip().lower()

           if not vendor_account_email:
               raise ValueError("vendor_account_email (or contact email) is required")

           # Create or get VendorAccount (case-insensitive)
           vendor_account = (
               VendorAccount.query
               .filter(func.lower(VendorAccount.email) == vendor_account_email)
               .first()
           )
           if not vendor_account:
               vendor_account = VendorAccount(email=vendor_account_email)
               db.session.add(vendor_account)
               db.session.flush()
           else:
               current_app.logger.info(f"Found existing VendorAccount with ID: {vendor_account.id}")

           # Keep normalized value for downstream workflows and transparency
           data["vendor_account_email"] = vendor_account_email

           timing_data = data.get("timing", {})
           opening_parsed = VendorService.safe_strptime(timing_data.get("opening_time"), "%I:%M %p")
           closing_parsed = VendorService.safe_strptime(timing_data.get("closing_time"), "%I:%M %p")
           if not opening_parsed or not closing_parsed:
               raise ValueError("Valid opening and closing times are required")
           timing = Timing(opening_time=opening_parsed.time(), closing_time=closing_parsed.time())
           db.session.add(timing)
           db.session.flush()

        # Step 1: Vendor creation with explicit account_id
           vendor = Vendor(
               cafe_name=data.get("cafe_name"),
               owner_name=data.get("owner_name"),
               description=data.get("description", ""),
               business_registration_id=None,
               timing_id=timing.id,
               account_id=vendor_account.id if vendor_account else None
           )
           db.session.add(vendor)
           db.session.flush()
           current_app.logger.info(f"Vendor created with ID: {vendor.id}, Account ID: {vendor.account_id}")

        # Verify the relationship works
           if vendor_account:
              try:
                 test_account = vendor.account  # This should work if relationship is correct
              except Exception as e:
                 current_app.logger.warning(f"Vendor account relationship issue: {e}")

        # ✅ UPDATED Step 2: Vendor PIN - Use provided or generate
           provided_pin = data.get("vendor_pin")
           if provided_pin and provided_pin.strip():
               # Validate PIN format
               if not re.match(r'^\d{4}$', provided_pin.strip()):
                   raise ValueError("PIN must be exactly 4 digits")
               pin_code = provided_pin.strip()
               current_app.logger.info(f"Using provided PIN for vendor {vendor.id}")
           else:
               pin_code = generate_unique_vendor_pin()
               current_app.logger.info(f"Generated PIN for vendor {vendor.id}")
           
           vendor_pin = VendorPin(
               vendor_id=vendor.id,
               pin_code=pin_code
           )
           db.session.add(vendor_pin)
           
           # ✅ ADDED: Store provided password temporarily if given
           provided_password = data.get("vendor_password")
           if provided_password and provided_password.strip():
               if len(provided_password.strip()) < 6:
                   raise ValueError("Password must be at least 6 characters")
               vendor._temp_password = provided_password.strip()  # Temporary storage
               current_app.logger.info(f"Manual password provided for vendor {vendor.id}")
           else:
               vendor._temp_password = None
               current_app.logger.info(f"Will auto-generate password for vendor {vendor.id}")

        # Step 3: Contact Info
           contact = data.get("contact_info", {}) or {}
           contact_email = (contact.get("email") or vendor_account_email).strip().lower()
           contact_info = ContactInfo(
              email=contact_email,
              phone=contact.get("phone"),
              parent_id=vendor.id,
              parent_type="vendor"
           )
           db.session.add(contact_info)

        # Step 4: Address
           address = data.get("physicalAddress", {})
           physical_address = PhysicalAddress(
               address_type=address.get("address_type"),
               addressLine1=address.get("addressLine1"),
               addressLine2=address.get("addressLine2"),
               pincode=address.get("pincode"),
               state=address.get("state"),
               country=address.get("country"),
               latitude=address.get("latitude"),
               longitude=address.get("longitude"),
               parent_id=vendor.id,
               parent_type="vendor"
           )
           db.session.add(physical_address)

        # Step 5: Business Registration with safe parsing
           registration = data.get("business_registration_details", {})
           registration_date_str = registration.get("registration_date")
        
           if registration_date_str:
               registration_date_parsed = VendorService.safe_strptime(registration_date_str, "%Y-%m-%d")
               if registration_date_parsed:
                  registration_date = registration_date_parsed.date()
               else:
                   registration_date = datetime.now().date()
           else:
               registration_date = datetime.now().date()
        
           business_registration = BusinessRegistration(
                registration_number=registration.get("registration_number"),
                registration_date=registration_date
            )
           db.session.add(business_registration)

        # Step 6: Timing with safe parsing
           timing_data = data.get("timing", {})
           opening_time_str = timing_data.get("opening_time")
           closing_time_str = timing_data.get("closing_time")
        
           if not opening_time_str or not closing_time_str:
              raise ValueError("Opening time and closing time are required")
        
           opening_time_parsed = VendorService.safe_strptime(opening_time_str, "%I:%M %p")
           closing_time_parsed = VendorService.safe_strptime(closing_time_str, "%I:%M %p")
        
           if not opening_time_parsed or not closing_time_parsed:
               raise ValueError(f"Invalid time format: opening_time={opening_time_str}, closing_time={closing_time_str}")
        
           opening_time = opening_time_parsed.time()
           closing_time = closing_time_parsed.time()

           timing.opening_time = opening_time
           timing.closing_time = closing_time

        # Step 7: Update Vendor with foreign keys
           db.session.flush()
           vendor.business_registration_id = business_registration.id
           vendor.timing_id = timing.id
           db.session.flush()

        # Step 8: Opening Days
           opening_day_data = data.get("opening_day", {})
           opening_days = [
                OpeningDay(day=day, is_open=is_open, vendor_id=vendor.id)
                for day, is_open in opening_day_data.items()
            ]
           db.session.add_all(opening_days)

                # Step 9: Amenities
           # ✅ All default amenities — always created, default False
           DEFAULT_AMENITIES = [
               "24/7",
               "Parking",
               "seating_area",
               "sound_system",
               "washroom",
               "air_conditioner",
               "food",
           ]

           # Get amenities from payload (if any)
           payload_amenities = data.get("amenities", {})

           # Merge: default list + payload values, fallback to False
           amenities = [
               Amenity(
                   name=amenity_name,
                   available=payload_amenities.get(amenity_name, False),
                   vendor_id=vendor.id
               )
               for amenity_name in DEFAULT_AMENITIES
           ]
           db.session.add_all(amenities)
           current_app.logger.info(f"Created {len(amenities)} amenity records for vendor {vendor.id}")



        # Step 10: Available Games
           available_games_data = data.get("available_games", {})
           available_games_instances = [
                AvailableGame(
                   game_name=game_name,
                   total_slot=details.get("total_slot", 0),
                   single_slot_price=details.get("single_slot_price", 0),
                   vendor_id=vendor.id
                ) for game_name, details in available_games_data.items()
            ]
           db.session.add_all(available_games_instances)
           db.session.flush()
           
                      # ✅ UPDATED Step 10.5: Create Console Records WITH Child Tables AND Link to AvailableGame
           current_app.logger.debug("Creating console records for the vendor.")
           console_brand_map = {
               'pc': 'Custom Build',
               'ps5': 'Sony',
               'xbox': 'Microsoft',
               'vr': 'Meta/Oculus'
           }
           
           console_model_map = {
               'pc': 'Gaming PC',
               'ps5': 'PlayStation 5',
               'xbox': 'Xbox Series X',
               'vr': 'Quest 2/3'
           }
           
           # ✅ Create a mapping of game_name to AvailableGame instance
           available_games_map = {game.game_name.lower(): game for game in available_games_instances}
           
           all_consoles = []
           for game_name, details in available_games_data.items():
               total_slots = details.get("total_slot", 0)
               game_type = game_name.lower()
               current_app.logger.debug(f"Creating {total_slots} consoles for game type: {game_type}")
               
               # ✅ Get the corresponding AvailableGame instance
               available_game = available_games_map.get(game_type)
               if not available_game:
                   current_app.logger.warning(f"No AvailableGame found for game_type: {game_type}")
                   continue
               
               for slot_num in range(1, total_slots + 1):
                   # Create Console
                   console = Console(
                       vendor_id=vendor.id,
                       console_number=slot_num,
                       model_number=console_model_map.get(game_type, 'Unknown'),
                       serial_number=f"{vendor.id}-{game_type.upper()}-{slot_num:03d}-{datetime.now().strftime('%Y%m%d')}",
                       brand=console_brand_map.get(game_type, 'Generic'),
                       console_type=game_type,
                       release_date=None,
                       description=f"{game_type.upper()} Console #{slot_num} for {vendor.cafe_name}"
                   )
                   db.session.add(console)
                   db.session.flush()  # Get console.id
                   
                   # ✅ LINK Console to AvailableGame (Many-to-Many)
                   available_game.consoles.append(console)
                   
                   # Create child records
                   hardware_spec = HardwareSpecification(
                       console_id=console.id,
                       processor_type="" if game_type == "pc" else None,
                       graphics_card="" if game_type == "pc" else None,
                       ram_size="" if game_type == "pc" else None,
                       storage_capacity="" if game_type == "pc" else None,
                       connectivity="" if game_type == "pc" else None,
                       console_model_type=console_model_map.get(game_type, "")
                   )
                   db.session.add(hardware_spec)
                   
                   maintenance_status = MaintenanceStatus(
                       console_id=console.id,
                       available_status="available",
                       condition="new",
                       last_maintenance=datetime.now().date(),
                       next_maintenance=(datetime.now() + timedelta(days=90)).date(),
                       maintenance_notes="Initial setup during onboarding"
                   )
                   db.session.add(maintenance_status)
                   
                   price_and_cost = PriceAndCost(
                       console_id=console.id,
                       price=0,
                       rental_price=details.get("single_slot_price", 0),
                       warranty_period="1 year",
                       insurance_status="notInsured"
                   )
                   db.session.add(price_and_cost)
                   
                   additional_details = AdditionalDetails(
                       console_id=console.id,
                       supported_games="",
                       accessories=""
                   )
                   db.session.add(additional_details)
                   
                   all_consoles.append(console)
                   
           if all_consoles:
               db.session.flush()  # Flush all changes including the association
               current_app.logger.info(f"Created {len(all_consoles)} console records with associations for vendor {vendor.id}")
           else:
               current_app.logger.warning(f"No consoles created for vendor {vendor.id}")



           current_app.logger.info("onboarding_stage request_id=%s stage=slot_generation", getattr(g, "request_id", ""))
        # Preserve each day's hours and duration; build the union of reusable slots.
           schedule = data.get("day_schedule") or {
               day: {"open": opening_time_str, "close": closing_time_str,
                     "closed": not is_open, "slot_duration": data.get("slot_duration", 30)}
               for day, is_open in opening_day_data.items()
           }
           slot_windows = set()
           for day, config in schedule.items():
               if config.get("closed"):
                   continue
               duration = int(config.get("slot_duration", 30))
               if duration not in (15, 30, 45, 60, 90, 120):
                   raise ValueError("Invalid slot duration")
               opens = VendorService.safe_strptime(config.get("open"), "%I:%M %p")
               closes = VendorService.safe_strptime(config.get("close"), "%I:%M %p")
               if not opens or not closes:
                   raise ValueError("Invalid daily operating hours")
               db.session.add(VendorDaySlotConfig(
                   vendor_id=vendor.id, day=day,
                   opening_time=opens.strftime("%H:%M"), closing_time=closes.strftime("%H:%M"),
                   slot_duration=duration,
               ))
               if closes <= opens:
                   closes += timedelta(days=1)
               while opens + timedelta(minutes=duration) <= closes:
                   ends = opens + timedelta(minutes=duration)
                   slot_windows.add((opens.time(), ends.time()))
                   opens = ends
           db.session.add_all([
               Slot(gaming_type_id=game.id, start_time=start, end_time=end,
                    available_slot=game.total_slot, is_available=True)
               for game in available_games_instances for start, end in sorted(slot_windows)
           ])
           db.session.flush()

           # ✅ NEW Step 11.5: Create VendorGame entries (Link games to consoles)
           current_app.logger.debug("Creating vendor game associations for consoles.")
           try:
               # Map console_type to platform names in your Game table
               platform_mapping = {
                   'pc': 'PC',
                   'ps5': 'PlayStation 5',
                   'xbox': 'Xbox One',
                   'vr': 'PC'
               }
               
               vendor_games_created = 0
               for console in all_consoles:
                   # Get platform name for this console type
                   platform_name = platform_mapping.get(console.console_type, 'PC')
                   
                   # ✅ Query top 3 highest-rated games for this platform dynamically
                   games = Game.query.filter_by(platform=platform_name)\
                                     .order_by(Game.average_rating.desc())\
                                     .limit(3)\
                                     .all()
                   
                   if not games:
                       current_app.logger.warning(f"No games found for platform: {platform_name}, skipping console {console.id}")
                       continue
                   
                   for game in games:
                       try:
                           vendor_game = VendorGame(
                               vendor_id=vendor.id,
                               game_id=game.id,
                               console_id=console.id,
                               is_available=True
                               # ✅ NO price_per_hour - it's now a dynamic @property
                               # Price is auto-fetched from AvailableGame.single_slot_price
                               # or from active ConsolePricingOffer if exists
                           )
                           db.session.add(vendor_game)
                           vendor_games_created += 1
                           current_app.logger.debug(f"Added game '{game.name}' (ID:{game.id}) to console {console.id} ({console.console_type})")
                       except Exception as inner_e:
                           # Abort so no partially-created account can be committed.
                           current_app.logger.error("Unable to link game %s to console %s", game.id, console.id)
                           raise
               
               if vendor_games_created > 0:
                   db.session.flush()
                   current_app.logger.info(f"✅ Created {vendor_games_created} vendor game associations for vendor {vendor.id}")
               else:
                   current_app.logger.warning(f"No vendor games created for vendor {vendor.id}")
                   
           except Exception as e:
               current_app.logger.error(f"Error creating vendor games: {e}")
               raise

           db.session.commit() if commit else db.session.flush()


        # Final verification
           if vendor_account:
               final_account = VendorAccount.query.get(vendor_account.id)
               final_vendor = Vendor.query.get(vendor.id)
               current_app.logger.info(f"FINAL VERIFICATION:")
               current_app.logger.info(f"- VendorAccount exists: {final_account is not None}")
               current_app.logger.info(f"- Vendor account_id: {final_vendor.account_id}")
            
            

        # Step 12: Vendor-specific table creations
           VendorService.create_vendor_slot_table(vendor.id, commit=commit)
           VendorService.create_vendor_console_availability_table(vendor.id, commit=commit)
           VendorService.create_vendor_dashboard_table(vendor.id, commit=commit)
           VendorService.create_vendor_promo_table(vendor.id, commit=commit)

           current_app.logger.info(f"Vendor onboarding completed successfully: {vendor.id}")
           return vendor

        except Exception as e:
          db.session.rollback()
          raise
    
    @staticmethod
    def deboard_vendor(vendor_id):
        current_app.logger.info(f"Starting deboarding process for Vendor ID: {vendor_id}")
        try:
            vendor = Vendor.query.get(vendor_id)
            if not vendor:
                raise ValueError(f"No vendor found with ID {vendor_id}")

            # Step 0: Handle payment mappings, transactions and bookings
            current_app.logger.debug("Handling payment mappings, transactions and bookings for this vendor's slots")

            slot_ids_subquery = db.session.query(Slot.id).filter(
                Slot.gaming_type_id.in_(
                    db.session.query(AvailableGame.id).filter_by(vendor_id=vendor_id)
                )
            )

            # Get booking IDs first
            booking_ids = [b[0] for b in db.session.query(Booking.id).filter(
                Booking.slot_id.in_(slot_ids_subquery)
            ).all()]
            
            if booking_ids:
                # First delete payment transaction mappings for these bookings
                db.session.execute(text("""
                    DELETE FROM payment_transaction_mappings
                    WHERE transaction_id IN (
                        SELECT id FROM transactions WHERE booking_id = ANY(:booking_ids)
                    )
                """), {'booking_ids': booking_ids})

                # Then delete all transactions for this vendor
                Transaction.query.filter(
                    db.or_(
                        Transaction.booking_id.in_(booking_ids),
                        Transaction.vendor_id == vendor_id
                    )
                ).delete(synchronize_session=False)

                # Finally delete the bookings
                Booking.query.filter(Booking.id.in_(booking_ids)).delete(synchronize_session=False)

            # Step 1: Delete related Slots (via AvailableGames)
            current_app.logger.debug("Deleting related Slots")
            Slot.query.filter(
                Slot.gaming_type_id.in_(
                    db.session.query(AvailableGame.id).filter_by(vendor_id=vendor_id)
                )
            ).delete(synchronize_session=False)

            # Step 2: First delete available_game_console associations
            current_app.logger.debug("Deleting available_game_console associations")
            db.session.execute(text("""
                DELETE FROM available_game_console
                WHERE available_game_id IN (
                    SELECT id FROM available_games WHERE vendor_id = :vendor_id
                )
            """), {'vendor_id': vendor_id})

            # Step 3: Delete Available Games
            current_app.logger.debug("Deleting Available Games")
            AvailableGame.query.filter_by(vendor_id=vendor_id).delete(synchronize_session=False)

            # Step 3: Delete Amenities
            current_app.logger.debug("Deleting Amenities")
            Amenity.query.filter_by(vendor_id=vendor_id).delete(synchronize_session=False)

            # Step 4: Delete Opening Days
            current_app.logger.debug("Deleting Opening Days")
            OpeningDay.query.filter_by(vendor_id=vendor_id).delete(synchronize_session=False)

            # Step 5: Nullify foreign key references before deleting Timing and BusinessRegistration
            current_app.logger.debug("Nullifying vendor timing_id and business_registration_id")
            vendor.timing_id = None
            vendor.business_registration_id = None
            db.session.flush()

            # Step 6: Delete Timing
            current_app.logger.debug("Deleting Timing")
            if vendor.timing_id:
                Timing.query.filter_by(id=vendor.timing_id).delete(synchronize_session=False)

            # Step 7: Delete Business Registration
            current_app.logger.debug("Deleting Business Registration")
            if vendor.business_registration_id:
                BusinessRegistration.query.filter_by(id=vendor.business_registration_id).delete(synchronize_session=False)

            # Step 8: Delete Physical Address
            current_app.logger.debug("Deleting Physical Address")
            PhysicalAddress.query.filter_by(parent_id=vendor_id, parent_type="vendor").delete(synchronize_session=False)

            # Step 9: Delete Contact Info
            current_app.logger.debug("Deleting Contact Info")
            ContactInfo.query.filter_by(parent_id=vendor_id, parent_type="vendor").delete(synchronize_session=False)

            # Step 10: Delete Vendor Pin
            current_app.logger.debug("Deleting Vendor Pin")
            VendorPin.query.filter_by(vendor_id=vendor_id).delete(synchronize_session=False)

            # Step 11: Delete Vendor Documents
            current_app.logger.debug("Deleting Vendor Documents")
            Document.query.filter_by(vendor_id=vendor_id).delete(synchronize_session=False)

            # Step 12: Delete Extra Service Menu Images and Menus
            current_app.logger.debug("Deleting Extra Service Menu Images")
            
            # First get menu IDs linked to this vendor's extra services
            menu_ids = [m[0] for m in db.session.execute(text("""
                SELECT m.id FROM extra_service_menus m
                JOIN extra_service_categories c ON m.category_id = c.id
                WHERE c.vendor_id = :vendor_id
            """), {'vendor_id': vendor_id}).fetchall()]
            
            if menu_ids:
                # Delete images for these menus
                db.session.execute(text("""
                    DELETE FROM extra_service_menu_images
                    WHERE menu_id = ANY(:menu_ids)
                """), {'menu_ids': menu_ids})
                
                # Then delete the menus
                db.session.execute(text("""
                    DELETE FROM extra_service_menus
                    WHERE id = ANY(:menu_ids)
                """), {'menu_ids': menu_ids})

            # Step 13: Delete User Passes first
            current_app.logger.debug("Deleting User Passes linked to vendor's cafe passes")
            db.session.execute(text("""
                DELETE FROM user_passes
                WHERE cafe_pass_id IN (
                    SELECT id FROM cafe_passes WHERE vendor_id = :vendor_id
                )
            """), {'vendor_id': vendor_id})

            # Step 13: Delete Cafe Passes
            current_app.logger.debug("Deleting Cafe Passes")
            db.session.execute(text("""
                DELETE FROM cafe_passes
                WHERE vendor_id = :vendor_id
            """), {'vendor_id': vendor_id})

            # Step 14: Delete Vendor record itself
            current_app.logger.debug("Deleting Vendor record")
            db.session.delete(vendor)

            # Step 14: Drop vendor-specific dynamic tables
            VendorService.drop_vendor_slot_table(vendor_id)
            VendorService.drop_vendor_console_availability_table(vendor_id)
            VendorService.drop_vendor_dashboard_table(vendor_id)
            VendorService.drop_vendor_promo_table(vendor_id)

            db.session.commit()
            current_app.logger.info(f"Successfully deboarded vendor ID: {vendor_id}")

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to deboard vendor {vendor_id}: {e}")
            raise

    @staticmethod
    def drop_vendor_slot_table(vendor_id):
        table_name = f"vendor_{vendor_id}_slot"
        db.session.execute(text(f'DROP TABLE IF EXISTS "{table_name}"'))
        current_app.logger.info(f"Dropped slot table: {table_name}")

    @staticmethod
    def drop_vendor_console_availability_table(vendor_id):
        table_name = f"vendor_{vendor_id}_console_availability"
        db.session.execute(text(f'DROP TABLE IF EXISTS "{table_name}"'))
        current_app.logger.info(f"Dropped console availability table: {table_name}")

    @staticmethod
    def drop_vendor_dashboard_table(vendor_id):
        table_name = f"vendor_{vendor_id}_dashboard"
        db.session.execute(text(f'DROP TABLE IF EXISTS "{table_name}"'))
        current_app.logger.info(f"Dropped dashboard table: {table_name}")

    @staticmethod
    def drop_vendor_promo_table(vendor_id):
        table_name = f"vendor_{vendor_id}_promo_detail"
        db.session.execute(text(f'DROP TABLE IF EXISTS "{table_name}"'))
        current_app.logger.info(f"Dropped promo table: {table_name}")

    @staticmethod
    def handle_documents(documents, files, drive_service, vendor_id):
        for doc_type, submitted in documents.items():
            if submitted and doc_type in files:
                file = files[doc_type]
                try:
                    drive_file_link = VendorService.upload_to_drive(drive_service, file, doc_type, vendor_id)
                    document = Document(
                        vendor_id=vendor_id,
                        document_type=doc_type,
                        file_path=drive_file_link
                    )
                    db.session.add(document)
                    current_app.logger.debug(f"Document {doc_type} uploaded successfully for vendor {vendor_id}")
                except Exception as e:
                    current_app.logger.error(f"Error handling document {doc_type} for vendor {vendor_id}: {e}")
                    raise
        db.session.commit()

    @staticmethod
    def generate_credentials_and_notify(vendor, *, activate=False, commit=True, notify=True):
        """Generate account credentials and notify vendor with login details."""

        contact_info = ContactInfo.query.filter_by(
            parent_id=vendor.id,
            parent_type="vendor"
        ).first()
        contact_email = (contact_info.email or "").strip().lower() if contact_info and contact_info.email else None
        parent_email = (vendor.account.email or "").strip().lower() if vendor.account and vendor.account.email else None
        email = parent_email or contact_email

        if not email:
            current_app.logger.error(f"No email found for vendor {vendor.id}")
            raise ValueError(f"No email found for vendor {vendor.id}")

        if parent_email:
            current_app.logger.debug(f"Using parent vendor account email for credentials: {parent_email}")
        else:
            current_app.logger.debug(f"Using contact email for credentials: {email}")

        current_app.logger.debug(f"Processing credentials for vendor {vendor.id} with login email: {email}")

        # Step 1: Reuse credentials only when this vendor is part of an existing account.
        existing_password_manager = None
        if vendor.account_id:
            existing_password_manager = (
                db.session.query(PasswordManager)
                .join(
                    Vendor,
                    and_(
                        Vendor.id == PasswordManager.parent_id,
                        PasswordManager.parent_type == 'vendor'
                    )
                )
                .filter(Vendor.account_id == vendor.account_id, Vendor.id != vendor.id)
                .order_by(PasswordManager.id.asc())
                .first()
            )

        if existing_password_manager:
            # Already has credentials — link this vendor to same account
            password = existing_password_manager.password or ""
            current_app.logger.info(f"Linked vendor {vendor.id} to existing account credentials.")
        else:
            # ✅ UPDATED: Check if password was provided during onboarding
            if hasattr(vendor, '_temp_password') and vendor._temp_password:
                password = vendor._temp_password
                current_app.logger.info(f"Using provided password for vendor {vendor.id}")
            else:
                # Generate new credentials
                _, password = generate_credentials()
                current_app.logger.info(f"Generated new password for vendor {vendor.id}")
            
            password_manager = PasswordManager(
               userid=vendor.id,
               password=generate_password_hash(password),
               parent_id=vendor.id,
               parent_type="vendor"
            )
            db.session.add(password_manager)
            db.session.flush()
            current_app.logger.info(f"Created new credentials for vendor {vendor.id}")

        # Step 2: Create VendorStatus regardless
        vendor_status = VendorStatus(
            vendor_id=vendor.id,
            status="active" if activate else "pending_verification"
         )
        db.session.add(vendor_status)
        db.session.flush()

        db.session.commit() if commit else db.session.flush()
        
        # ✅ UPDATED: Get the PIN and pass to email
        vendor_pin = VendorPin.query.filter_by(vendor_id=vendor.id).first()
        pin_code = vendor_pin.pin_code if vendor_pin else "N/A"

        # If password is hashed (existing account), don't send hashed value over email.
        password_to_email = password
        if isinstance(password_to_email, str) and (
            password_to_email.startswith("pbkdf2:") or
            password_to_email.startswith("scrypt:")
        ):
            password_to_email = None

        delivery = dict(password=password_to_email, email=email, pin_code=pin_code,
                        parent_email=parent_email, activated=activate)
        if notify:
            VendorService.send_welcome_email(vendor, **delivery)
        return delivery

    @staticmethod
    def get_drive_service():
        """Initialize and return the Google Drive service."""
        credentials = service_account.Credentials.from_service_account_file(
            current_app.config['GOOGLE_APPLICATION_CREDENTIALS'],
            scopes=['https://www.googleapis.com/auth/drive']
        )
        service = build('drive', 'v3', credentials=credentials)
        current_app.logger.debug("Google Drive service initialized.")
        return service

    @staticmethod
    def upload_to_drive(service, file, doc_type, vendor_id):
        """Upload a file to Google Drive and return the file link."""
        file_content = file.read()
        filename = f"{vendor_id}_{secure_filename(file.filename)}"
        file_metadata = {
            'name': filename,
            'parents': [current_app.config['GOOGLE_DRIVE_FOLDER_ID']],
            'mimeType': 'application/pdf'
        }
        media = MediaIoBaseUpload(io.BytesIO(file_content), mimetype='application/pdf')
        
        try:
            uploaded_file = service.files().create(body=file_metadata, media_body=media, fields='id, webViewLink').execute()
            current_app.logger.info(f"File uploaded to Google Drive: {uploaded_file.get('webViewLink')}")
            return uploaded_file.get('webViewLink')
        except Exception as e:
            current_app.logger.error(f"Google Drive upload error: {e}")
            raise Exception(f"Failed to upload {doc_type} to Google Drive.")

    @staticmethod
    def get_unverified_documents(vendor_id):
        """Fetch all unverified documents for the specified vendor."""
        try:
            # Query to fetch all documents with 'unverified' status for the given vendor ID
            unverified_documents = Document.query.filter_by(vendor_id=vendor_id, status='unverified').all()

            # Extract file paths and relevant information
            documents_data = [
                {
                    "id": doc.id,
                    "document_type": doc.document_type,
                    "file_path": doc.file_path,
                    "uploaded_at": doc.uploaded_at,
                    "status": doc.status
                }
                for doc in unverified_documents
            ]

            return { "data": documents_data}, 200

        except Exception as e:
            # Log the error and provide a structured error response
            current_app.logger.error(f"Error fetching unverified documents for vendor {vendor_id}: {e}")
            return {
                "status": "error",
                "message": "An error occurred while retrieving unverified documents.",
                "error": str(e)
            }, 500            

    @staticmethod
    def verify_document(document_id):
        """Mark a document as verified and set the vendor's status to active if all documents are verified."""
        try:
            # Find the document by ID and mark it as verified
            document = Document.query.get(document_id)
            if not document:
                return {"status": "error", "message": "Document not found"}, 404
            
            # Update document status
            document.status = 'verified'
            db.session.commit()
            current_app.logger.info(f"Document {document_id} marked as verified.")

            # Check if all documents for this vendor are verified
            vendor_id = document.vendor_id
            unverified_documents = Document.query.filter_by(vendor_id=vendor_id, status='unverified').count()
            
            if unverified_documents == 0:
                # If all documents are verified, set the vendor status to 'active'
                vendor_status = VendorStatus.query.filter_by(vendor_id=vendor_id).first()
                if vendor_status:
                    vendor_status.status = 'active'
                    vendor_status.updated_at = datetime.utcnow()
                    db.session.commit()
                    ping_vendors([vendor_id])
                    current_app.logger.info(f"Vendor {vendor_id} status updated to active.")
                else:
                    return {"status": "error", "message": "Vendor status record not found"}, 404

            return {"status": "success", "message": "Document verified successfully"}, 200

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error verifying document {document_id}: {e}")
            return {
                "status": "error",
                "message": "An error occurred while verifying the document.",
                "error": str(e)
            }, 500

    @staticmethod
    def verify_documents_and_update_vendor(document_ids):
        """
        Update specified documents' status to 'verified' and set the vendor's status to 'active'
        if all documents for the vendor are verified.
        
        :param document_ids: List of document IDs to verify
        :return: Response message and status code
        """
        try:
            # Update the status of specified documents to 'verified'
            documents = Document.query.filter(Document.id.in_(document_ids)).all()
            if not documents:
                return {'message': 'No documents found with the provided IDs'}, 404

            # Track vendors whose documents are verified
            vendor_ids = {doc.vendor_id for doc in documents}
            for document in documents:
                document.status = 'verified'
            db.session.commit()

            # Check if all documents for each vendor are verified
            activated_vendor_ids = []
            for vendor_id in vendor_ids:
                unverified_docs = Document.query.filter_by(vendor_id=vendor_id, status='unverified').count()
                
                # If no unverified documents remain, set the vendor status to 'active'
                if unverified_docs == 0:
                    vendor_status = VendorStatus.query.filter_by(vendor_id=vendor_id).first()
                    if vendor_status:
                        vendor_status.status = 'active'
                        vendor_status.updated_at = datetime.utcnow()
                    else:
                        # If no existing status, create a new active status for the vendor
                        vendor_status = VendorStatus(vendor_id=vendor_id, status='active')
                        db.session.add(vendor_status)
                    db.session.commit()
                    activated_vendor_ids.append(vendor_id)

            ping_vendors(activated_vendor_ids)
            return {'message': 'Documents verified and vendor status updated where applicable'}, 200

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error verifying documents: {e}")
            return {'message': 'An error occurred while verifying documents', 'error': str(e)}, 500

    @staticmethod
    def get_all_vendors_with_status():
        """
        Retrieve all vendors with their statuses, timing info, and relevant information for the salesperson dashboard.

        :return: List of dictionaries containing vendor information and statuses.
        """
        try:
            vendors_data = []

            results = db.session.query(
                Vendor.id.label('vendor_id'),
                Vendor.cafe_name,
                Vendor.owner_name,
                VendorStatus.status,
                Vendor.created_at,
                Vendor.updated_at,
                ContactInfo.email,
                ContactInfo.phone,
                PhysicalAddress.addressLine1,
                PhysicalAddress.addressLine2,
                PhysicalAddress.pincode,
                PhysicalAddress.state,
                PhysicalAddress.country,
                PhysicalAddress.latitude,
                PhysicalAddress.longitude,
                Timing.opening_time,
                Timing.closing_time,
                func.count(Document.id).label('total_documents'),
                func.sum(case((Document.status == 'verified', 1), else_=0)).label('verified_documents')
            ).join(
                VendorStatus, VendorStatus.vendor_id == Vendor.id
            ).join(
                Timing, Timing.id == Vendor.timing_id  # join timing table
            ).outerjoin(
                Document, Document.vendor_id == Vendor.id
            ).outerjoin(
                ContactInfo,
                and_(
                    ContactInfo.parent_id == Vendor.id,
                    ContactInfo.parent_type == 'vendor'
                )
            ).outerjoin(
                PhysicalAddress,
                and_(
                    PhysicalAddress.parent_id == Vendor.id,
                    PhysicalAddress.parent_type == 'vendor',
                    PhysicalAddress.is_active == True
                )
            ).group_by(
                Vendor.id, Vendor.cafe_name, Vendor.owner_name,
                VendorStatus.status, Vendor.created_at, Vendor.updated_at,
                ContactInfo.email, ContactInfo.phone,
                PhysicalAddress.addressLine1, PhysicalAddress.addressLine2,
                PhysicalAddress.pincode, PhysicalAddress.state, PhysicalAddress.country,
                PhysicalAddress.latitude, PhysicalAddress.longitude,
                Timing.opening_time, Timing.closing_time
            ).all()

            for result in results:
                vendor_payment_methods = payment_methods_map.get(result.vendor_id, {
                    "pay_in_cafe": False,
                    "hash_global_pass": False,
                    "cafe_specific_pass": False,
                    "Pay at Cafe": False,
                    "Hash": False,
                })
                accepted_payment_methods = {
                    "pay_in_cafe": bool(vendor_payment_methods.get("pay_in_cafe")),
                    "hash_global_pass": bool(vendor_payment_methods.get("hash_global_pass")),
                    "cafe_specific_pass": bool(vendor_payment_methods.get("cafe_specific_pass")),
                }
                accepted_payment_method_list = [
                    method_name
                    for method_name, enabled in accepted_payment_methods.items()
                    if enabled
                ]

                vendors_data.append({
                    "vendor_id": result.vendor_id,
                    "cafe_name": result.cafe_name,
                    "owner_name": result.owner_name,
                    "status": result.status,
                    "created_at": result.created_at,
                    "updated_at": result.updated_at,
                    "email": result.email,
                    "phone": result.phone,
                    "address": {
                        "addressLine1": result.addressLine1,
                        "addressLine2": result.addressLine2,
                        "pincode": result.pincode,
                        "state": result.state,
                        "country": result.country,
                        "longitude": result.longitude,
                        "latitude": result.latitude
                    },
                   # Convert time to string (e.g., 'HH:MM:SS')
                    "opening_time": result.opening_time.strftime("%H:%M:%S") if result.opening_time else None,
                    "closing_time": result.closing_time.strftime("%H:%M:%S") if result.closing_time else None,
                    "total_documents": result.total_documents,
                    "verified_documents": result.verified_documents
                })

            return {"vendors": vendors_data}

        except Exception as e:
            current_app.logger.error(f"Error in get_all_vendors_with_status: {e}")
            raise
        
    @staticmethod
    def get_all_gaming_cafe(include_inactive: bool = False):
        """
        Retrieve all vendors with their statuses, timing info, amenities, images,
        and payment methods for the salesperson dashboard. Returns ALL cafes.
        """
        try:
            vendors_data = []
            ist = ZoneInfo("Asia/Kolkata")
            today_key = datetime.now(ist).strftime("%a").lower()[:3]
            today_full = datetime.now(ist).strftime("%A").lower()

            def _normalize_time(value):
                if value is None:
                    return None
                try:
                    return value.strftime("%H:%M:%S")
                except Exception:
                    pass
                text = str(value).strip()
                if text in {"24:00", "24:00:00"}:
                    return "24:00:00"
                if text in {"00:00", "00:00:00"}:
                    return "00:00:00"
                for fmt in ("%H:%M:%S", "%H:%M", "%I:%M %p", "%I:%M%p"):
                    try:
                        return datetime.strptime(text, fmt).strftime("%H:%M:%S")
                    except ValueError:
                        continue
                return text or None

            latest_status_ts = (
                db.session.query(
                    VendorStatus.vendor_id.label("vendor_id"),
                    func.max(VendorStatus.updated_at).label("updated_at"),
                )
                .group_by(VendorStatus.vendor_id)
                .subquery()
            )
            latest_status = (
                db.session.query(
                    VendorStatus.vendor_id.label("vendor_id"),
                    VendorStatus.status.label("status"),
                )
                .join(
                    latest_status_ts,
                    and_(
                        latest_status_ts.c.vendor_id == VendorStatus.vendor_id,
                        latest_status_ts.c.updated_at == VendorStatus.updated_at,
                    ),
                )
                .subquery()
            )

            # Step 1: Fetch core vendor data with a single JOIN query (no pagination)
            query = db.session.query(
                Vendor.id.label('vendor_id'),
                Vendor.cafe_name,
                Vendor.display_name,
                Vendor.owner_name,
                latest_status.c.status,
                Vendor.created_at,
                Vendor.updated_at,
                ContactInfo.email,
                ContactInfo.phone,
                PhysicalAddress.addressLine1,
                PhysicalAddress.addressLine2,
                PhysicalAddress.pincode,
                PhysicalAddress.state,
                PhysicalAddress.country,
                PhysicalAddress.latitude,
                PhysicalAddress.longitude,
                Timing.opening_time,
                Timing.closing_time,
                func.count(Document.id).label('total_documents'),
                func.sum(case((Document.status == 'verified', 1), else_=0)).label('verified_documents')
            ).outerjoin(
                latest_status, latest_status.c.vendor_id == Vendor.id
            ).join(
                Timing, Timing.id == Vendor.timing_id
            ).outerjoin(
                Document, Document.vendor_id == Vendor.id
            ).outerjoin(
                ContactInfo,
                and_(ContactInfo.parent_id == Vendor.id, ContactInfo.parent_type == 'vendor')
            ).outerjoin(
                PhysicalAddress,
                and_(
                    PhysicalAddress.parent_id == Vendor.id,
                    PhysicalAddress.parent_type == 'vendor',
                    PhysicalAddress.is_active == True
                )
            )

            if not include_inactive:
                query = query.filter(func.lower(func.coalesce(latest_status.c.status, "pending_verification")) == "active")

            results = query.group_by(
                Vendor.id,
                Vendor.cafe_name,
                Vendor.display_name,
                Vendor.owner_name,
                latest_status.c.status,
                Vendor.created_at,
                Vendor.updated_at,
                ContactInfo.email,
                ContactInfo.phone,
                PhysicalAddress.addressLine1,
                PhysicalAddress.addressLine2,
                PhysicalAddress.pincode,
                PhysicalAddress.state,
                PhysicalAddress.country,
                PhysicalAddress.latitude,
                PhysicalAddress.longitude,
                Timing.opening_time,
                Timing.closing_time
            ).order_by(
                Vendor.id
            ).all()

            if not results:
                return {"vendors": []}

            vendor_ids = [result.vendor_id for result in results]
            subscription_map = {}
            enforce_subscription_filter = False
            try:
                from services.super_admin_service import SuperAdminService
                subscription_map = SuperAdminService._subscription_snapshot_map(vendor_ids)  # noqa: SLF001
                enforce_subscription_filter = not include_inactive
            except Exception as sub_exc:
                current_app.logger.warning("Failed to load subscription snapshot for app listing: %s", sub_exc)

            # Step 1.5: Fetch per-day operating hours (dashboard config)
            config_rows = (
                db.session.query(
                    VendorDaySlotConfig.vendor_id,
                    VendorDaySlotConfig.day,
                    VendorDaySlotConfig.opening_time,
                    VendorDaySlotConfig.closing_time
                )
                .filter(VendorDaySlotConfig.vendor_id.in_(vendor_ids))
                .all()
            )
            config_map = {}
            for row in config_rows:
                dkey = str(row.day or "").strip().lower()
                if not dkey:
                    continue
                vendor_cfg = config_map.setdefault(row.vendor_id, {})
                if dkey not in vendor_cfg:
                    vendor_cfg[dkey] = {
                        "open": row.opening_time,
                        "close": row.closing_time,
                    }
                short_key = dkey[:3] if len(dkey) > 3 else dkey
                if short_key and short_key not in vendor_cfg:
                    vendor_cfg[short_key] = vendor_cfg[dkey]

            # Step 2: Fetch all amenities in ONE query
            amenities = db.session.query(
                Amenity.vendor_id,
                Amenity.name,
                Amenity.available
            ).filter(Amenity.vendor_id.in_(vendor_ids)).all()

            amenities_map = {}
            for amenity in amenities:
                amenities_map.setdefault(amenity.vendor_id, []).append({
                    "name": amenity.name,
                    "available": amenity.available
                })

            # Step 3: Fetch all images in ONE query
            images = db.session.query(
                Image.vendor_id,
                Image.image_id,
                Image.path,
                Image.public_id,
                Image.url
            ).filter(Image.vendor_id.in_(vendor_ids)).order_by(Image.vendor_id, Image.id).all()

            images_map = {}
            seen_public_ids = set()
            for img in images:
                # Several legacy rows point at one shared Cloudinary file; show it once.
                key = (img.vendor_id, img.public_id or img.url)
                if key in seen_public_ids:
                    continue
                seen_public_ids.add(key)
                images_map.setdefault(img.vendor_id, []).append({
                    "image_id": img.image_id,
                    "url": img.url,
                    "public_id": img.public_id
                })

            # Step 4: Fetch payment methods for ALL vendors in ONE query (no N+1)
            payment_methods_map = VendorService.get_payment_methods_for_vendors(vendor_ids)

            # Step 5: Combine all datasets
            for result in results:
                sub_snapshot = subscription_map.get(result.vendor_id)
                if enforce_subscription_filter and not bool((sub_snapshot or {}).get("is_active", False)):
                    continue

                vendor_cfg = config_map.get(result.vendor_id, {})
                cfg = (
                    vendor_cfg.get(today_key)
                    or vendor_cfg.get(today_full)
                    or vendor_cfg.get(today_full[:3])
                    or None
                )
                cfg_open_raw = cfg.get("open") if cfg else None
                cfg_close_raw = cfg.get("close") if cfg else None
                cfg_open_norm = _normalize_time(cfg_open_raw) if cfg else None
                cfg_close_norm = _normalize_time(cfg_close_raw) if cfg else None
                if cfg_open_norm and cfg_close_norm and cfg_open_norm == cfg_close_norm:
                    cfg_open_norm = "00:00:00"
                    cfg_close_norm = "24:00:00"

                vendor_payment_methods = payment_methods_map.get(result.vendor_id, {
                    "pay_in_cafe": False,
                    "hash_global_pass": False,
                    "cafe_specific_pass": False,
                    "Pay at Cafe": False,
                    "Hash": False,
                })
                accepted_payment_methods = {
                    "pay_in_cafe": bool(vendor_payment_methods.get("pay_in_cafe")),
                    "hash_global_pass": bool(vendor_payment_methods.get("hash_global_pass")),
                    "cafe_specific_pass": bool(vendor_payment_methods.get("cafe_specific_pass")),
                }
                accepted_payment_method_list = [
                    method_name
                    for method_name, enabled in accepted_payment_methods.items()
                    if enabled
                ]

                vendors_data.append({
                    "vendor_id": result.vendor_id,
                    "cafe_name": result.display_name or result.cafe_name,
                    "display_name": result.display_name,
                    "owner_name": result.owner_name,
                    "status": result.status,
                    "created_at": result.created_at.isoformat() if result.created_at else None,
                    "updated_at": result.updated_at.isoformat() if result.updated_at else None,
                    "email": result.email,
                    "phone": result.phone,
                    "address": {
                        "addressLine1": result.addressLine1,
                        "addressLine2": result.addressLine2,
                        "pincode": result.pincode,
                        "state": result.state,
                        "country": result.country,
                        "longitude": result.longitude,
                        "latitude": result.latitude
                    },
                    "opening_time": cfg_open_norm or _normalize_time(result.opening_time),
                    "closing_time": cfg_close_norm or _normalize_time(result.closing_time),
                    "total_documents": result.total_documents,
                    "verified_documents": result.verified_documents,
                    "amenities": amenities_map.get(result.vendor_id, []),
                    "images": images_map.get(result.vendor_id, []),
                    "subscription": sub_snapshot,
                    "payment_methods": vendor_payment_methods,
                    "accepted_payment_methods": accepted_payment_methods,
                    "accepted_payment_method_list": accepted_payment_method_list,
                })

            return {"vendors": vendors_data}

        except Exception as e:
            current_app.logger.error(f"Error in get_all_gaming_cafe: {e}")
            raise

    @staticmethod
    def _encode_search_cursor(value, vendor_id, sort="price"):
        payload = {"value": float(value or 0), "vendor_id": int(vendor_id), "sort": str(sort or "price")}
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")

    @staticmethod
    def _decode_search_cursor(cursor):
        if not cursor:
            return None
        try:
            padded = str(cursor) + ("=" * (-len(str(cursor)) % 4))
            payload = json.loads(base64.urlsafe_b64decode(padded.encode("utf-8")).decode("utf-8"))
            return {
                "value": float(payload.get("value", payload.get("price", 0))),
                "vendor_id": int(payload.get("vendor_id", 0)),
                "sort": str(payload.get("sort", "price")),
            }
        except Exception:
            return None

    @staticmethod
    def search_gaming_cafes(
        game_id=None,
        game_name=None,
        min_price=None,
        max_price=None,
        city=None,
        pincode=None,
        lat=None,
        lng=None,
        radius_km=None,
        open_now=False,
        limit=20,
        cursor=None,
        sort="price",
    ):
        """
        Lightweight app discovery search for cafes offering a game.
        Designed for high read volume: indexed filters, cursor pagination, and short Redis cache.
        """
        try:
            limit = max(1, min(int(limit or 20), 50))
        except Exception:
            limit = 20

        allowed_sorts = {"distance", "price", "rating", "popular"}
        requested_sort = str(sort or "price").strip().lower()
        if requested_sort not in allowed_sorts:
            requested_sort = "price"

        resolved_game_name = None
        if game_id:
            try:
                game = db.session.get(Game, int(game_id))
                resolved_game_name = game.name if game else None
            except Exception:
                resolved_game_name = None

        normalized_game_name = str(game_name or resolved_game_name or "").strip().lower()
        normalized_city = str(city or "").strip().lower()
        normalized_pincode = str(pincode or "").strip()

        cursor_data = VendorService._decode_search_cursor(cursor)
        try:
            min_price_value = float(min_price) if min_price not in (None, "") else None
        except Exception:
            min_price_value = None
        try:
            max_price_value = float(max_price) if max_price not in (None, "") else None
        except Exception:
            max_price_value = None

        try:
            lat_value = float(lat) if lat not in (None, "") else None
            lng_value = float(lng) if lng not in (None, "") else None
            radius_value = float(radius_km) if radius_km not in (None, "") else None
        except Exception:
            lat_value = lng_value = radius_value = None

        if requested_sort == "distance" and (lat_value is None or lng_value is None):
            requested_sort = "price"

        cache_payload = {
            "game_id": int(game_id) if str(game_id or "").isdigit() else None,
            "game_name": normalized_game_name,
            "min_price": min_price_value,
            "max_price": max_price_value,
            "city": normalized_city,
            "pincode": normalized_pincode,
            "lat": round(lat_value, 4) if lat_value is not None else None,
            "lng": round(lng_value, 4) if lng_value is not None else None,
            "radius_km": radius_value,
            "open_now": bool(open_now),
            "limit": limit,
            "sort": requested_sort,
            "cursor": cursor_data,
        }
        cache_key = f"cafe_search:v2:{json.dumps(cache_payload, sort_keys=True, separators=(',', ':'))}"
        try:
            cached = redis_client.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            cached = None

        ist = ZoneInfo("Asia/Kolkata")
        now = datetime.now(ist)
        current_day = now.strftime("%A").lower()
        current_day_short = now.strftime("%a").lower()
        current_time = now.strftime("%H:%M:%S")

        where = [
            "LOWER(COALESCE(ls.status, 'pending_verification')) = 'active'",
        ]
        params = {
            "limit": limit + 1,
            "current_day": current_day,
            "current_day_short": current_day_short,
            "current_time": current_time,
            "game_id": int(game_id) if str(game_id or "").isdigit() else None,
            "game_name": normalized_game_name or None,
            "min_price": min_price_value,
            "max_price": max_price_value,
            "city": normalized_city or None,
            "pincode": normalized_pincode or None,
            "lat": lat_value,
            "lng": lng_value,
            "radius_km": radius_value,
            "cursor_value": cursor_data["value"] if cursor_data and cursor_data.get("sort") == requested_sort else None,
            "cursor_vendor_id": cursor_data["vendor_id"] if cursor_data else None,
            "current_date": now.date(),
        }

        if params["game_id"] is not None:
            where.append("""(
                (
                    vgm.vendor_id IS NOT NULL
                    AND (
                        :game_name IS NULL
                        OR LOWER(ag.game_name) = :game_name
                        OR LOWER(ag.game_name) LIKE CONCAT('%', :game_name, '%')
                    )
                )
                OR (:game_name IS NOT NULL AND LOWER(ag.game_name) = :game_name)
            )""")
        elif params["game_name"]:
            where.append("LOWER(ag.game_name) LIKE CONCAT('%', :game_name, '%')")
        if min_price_value is not None:
            where.append("COALESCE(ao.offered_price, ag.single_slot_price) >= :min_price")
        if max_price_value is not None:
            where.append("COALESCE(ao.offered_price, ag.single_slot_price) <= :max_price")
        if normalized_city:
            where.append("""(
                LOWER(COALESCE(pa.addressLine2, '')) LIKE CONCAT('%', :city, '%')
                OR LOWER(COALESCE(pa.addressLine1, '')) LIKE CONCAT('%', :city, '%')
                OR LOWER(COALESCE(pa.state, '')) LIKE CONCAT('%', :city, '%')
            )""")
        if normalized_pincode:
            where.append("pa.pincode = :pincode")

        distance_sql = "NULL::double precision"
        if lat_value is not None and lng_value is not None:
            distance_sql = """
                CASE
                    WHEN pa.latitude ~ '^-?[0-9]+(\\.[0-9]+)?$'
                     AND pa.longitude ~ '^-?[0-9]+(\\.[0-9]+)?$'
                    THEN (
                        6371 * acos(
                            LEAST(1, GREATEST(-1,
                                cos(radians(:lat)) * cos(radians(CAST(pa.latitude AS double precision))) *
                                cos(radians(CAST(pa.longitude AS double precision)) - radians(:lng)) +
                                sin(radians(:lat)) * sin(radians(CAST(pa.latitude AS double precision)))
                            ))
                        )
                    )
                    ELSE NULL
                END
            """
            if radius_value is not None and radius_value > 0:
                where.append(f"({distance_sql}) <= :radius_km")

        sort_value_sql = "COALESCE(ao.offered_price, ag.single_slot_price)::double precision"
        order_sql = "effective_price ASC, v.id ASC"
        cursor_operator = ">"
        if requested_sort == "distance":
            sort_value_sql = f"COALESCE(({distance_sql}), 999999)::double precision"
            order_sql = "distance_sort_value ASC, v.id ASC"
        elif requested_sort == "rating":
            sort_value_sql = "COALESCE(vgm.game_rating, 0)::double precision"
            order_sql = "sort_value DESC, v.id ASC"
            cursor_operator = "<"
        elif requested_sort == "popular":
            sort_value_sql = "COALESCE(ag.total_slot, 0)::double precision"
            order_sql = "sort_value DESC, v.id ASC"
            cursor_operator = "<"

        if params["cursor_value"] is not None:
            if cursor_operator == "<":
                where.append(f"(({sort_value_sql}) < :cursor_value OR (({sort_value_sql}) = :cursor_value AND v.id > :cursor_vendor_id))")
            else:
                where.append(f"(({sort_value_sql}) > :cursor_value OR (({sort_value_sql}) = :cursor_value AND v.id > :cursor_vendor_id))")

        is_open_sql = """
            CASE
                WHEN COALESCE(vdsc.opening_time, t.opening_time) IS NULL
                  OR COALESCE(vdsc.closing_time, t.closing_time) IS NULL
                THEN false
                WHEN COALESCE(vdsc.opening_time, t.opening_time)::time = COALESCE(vdsc.closing_time, t.closing_time)::time
                THEN true
                WHEN COALESCE(vdsc.opening_time, t.opening_time)::time < COALESCE(vdsc.closing_time, t.closing_time)::time
                THEN :current_time::time BETWEEN COALESCE(vdsc.opening_time, t.opening_time)::time AND COALESCE(vdsc.closing_time, t.closing_time)::time
                ELSE :current_time::time >= COALESCE(vdsc.opening_time, t.opening_time)::time
                  OR :current_time::time <= COALESCE(vdsc.closing_time, t.closing_time)::time
            END
        """
        if open_now:
            where.append(f"({is_open_sql}) = true")

        sql = text(f"""
            WITH latest_status_ts AS (
                SELECT vendor_id, MAX(updated_at) AS updated_at
                FROM vendor_statuses
                GROUP BY vendor_id
            ),
            latest_status AS (
                SELECT vs.vendor_id, vs.status
                FROM vendor_statuses vs
                JOIN latest_status_ts lst
                  ON lst.vendor_id = vs.vendor_id
                 AND lst.updated_at = vs.updated_at
            ),
            vendor_game_match AS (
                SELECT
                    vg.vendor_id,
                    vg.game_id,
                    MAX(g.name) AS game_name,
                    MAX(COALESCE(g.average_rating, g.rawg_rating, 0)) AS game_rating
                FROM vendor_games vg
                JOIN games g ON g.id = vg.game_id
                WHERE :game_id IS NOT NULL
                  AND vg.game_id = :game_id
                  AND COALESCE(vg.is_available, true) = true
                GROUP BY vg.vendor_id, vg.game_id
            ),
            image_ranked AS (
                SELECT
                    vendor_id,
                    COALESCE(url, path) AS image_url,
                    ROW_NUMBER() OVER (PARTITION BY vendor_id ORDER BY id ASC) AS image_rank
                FROM images
                WHERE COALESCE(url, path) IS NOT NULL
            ),
            image_gallery AS (
                SELECT
                    vendor_id,
                    ARRAY_AGG(image_url ORDER BY image_rank) AS image_urls
                FROM image_ranked
                WHERE image_rank <= 3
                GROUP BY vendor_id
            ),
            active_offer AS (
                SELECT DISTINCT ON (available_game_id)
                    available_game_id,
                    offered_price
                FROM console_pricing_offers
                WHERE is_active = true
                  AND start_date <= :current_date
                  AND end_date >= :current_date
                  AND (
                    (start_date = end_date AND :current_time::time BETWEEN start_time AND end_time)
                    OR (start_date < end_date AND (
                        (start_date = :current_date AND :current_time::time >= start_time)
                        OR (end_date = :current_date AND :current_time::time <= end_time)
                        OR (:current_date > start_date AND :current_date < end_date)
                    ))
                  )
                ORDER BY available_game_id, offered_price ASC
            )
            SELECT
                v.id AS vendor_id,
                COALESCE(NULLIF(v.display_name, ''), v.cafe_name) AS cafe_name,
                v.display_name,
                ls.status,
                ci.phone,
                pa.addressLine1,
                pa.addressLine2,
                pa.pincode,
                pa.state,
                pa.country,
                pa.latitude,
                pa.longitude,
                ag.id AS available_game_id,
                ag.game_name,
                vgm.game_id AS normalized_game_id,
                vgm.game_name AS normalized_game_name,
                COALESCE(vgm.game_rating, 0) AS game_rating,
                ag.total_slot,
                ag.single_slot_price,
                ao.offered_price,
                COALESCE(ao.offered_price, ag.single_slot_price) AS effective_price,
                ig.image_urls,
                COALESCE(vdsc.opening_time, t.opening_time) AS opening_time,
                COALESCE(vdsc.closing_time, t.closing_time) AS closing_time,
                {is_open_sql} AS is_open_now,
                {distance_sql} AS distance_km,
                {sort_value_sql} AS sort_value,
                {sort_value_sql} AS distance_sort_value
            FROM available_games ag
            JOIN vendors v ON v.id = ag.vendor_id
            LEFT JOIN latest_status ls ON ls.vendor_id = v.id
            LEFT JOIN vendor_game_match vgm ON vgm.vendor_id = v.id
            JOIN timing t ON t.id = v.timing_id
            LEFT JOIN vendor_day_slot_config vdsc
              ON vdsc.vendor_id = v.id
             AND LOWER(vdsc.day) IN (:current_day, :current_day_short)
            LEFT JOIN contact_info ci
              ON ci.parent_id = v.id
             AND ci.parent_type = 'vendor'
            LEFT JOIN physical_address pa
              ON pa.parent_id = v.id
             AND pa.parent_type = 'vendor'
             AND pa.is_active = true
            LEFT JOIN image_gallery ig
              ON ig.vendor_id = v.id
            LEFT JOIN active_offer ao
              ON ao.available_game_id = ag.id
            WHERE {" AND ".join(where)}
            ORDER BY {order_sql}
            LIMIT :limit
        """)

        rows = db.session.execute(sql, params).mappings().all()
        rows_for_response = rows[:limit]
        vendor_ids = [row["vendor_id"] for row in rows_for_response]
        payment_methods_map = VendorService.get_payment_methods_for_vendors(vendor_ids) if vendor_ids else {}

        cafes = []
        for row in rows_for_response:
            payment_methods = payment_methods_map.get(row["vendor_id"], {})
            cafes.append({
                "vendor_id": row["vendor_id"],
                "cafe_name": row["cafe_name"],
                "display_name": row["display_name"],
                "status": row["status"],
                "phone": row["phone"],
                "address": {
                    "addressLine1": row["addressline1"],
                    "addressLine2": row["addressline2"],
                    "pincode": row["pincode"],
                    "state": row["state"],
                    "country": row["country"],
                    "latitude": row["latitude"],
                    "longitude": row["longitude"],
                },
                "matched_game": {
                    "available_game_id": row["available_game_id"],
                    "game_id": row["normalized_game_id"],
                    "game_name": row["game_name"],
                    "normalized_game_name": row["normalized_game_name"],
                    "total_slot": row["total_slot"],
                    "price": float(row["effective_price"] or 0),
                    "currency": "INR",
                },
                "starting_price": float(row["single_slot_price"] or 0),
                "offer_price": float(row["offered_price"]) if row["offered_price"] is not None else None,
                "images": list(row["image_urls"] or []),
                "primary_image_url": (row["image_urls"] or [None])[0],
                "opening_time": str(row["opening_time"]) if row["opening_time"] else None,
                "closing_time": str(row["closing_time"]) if row["closing_time"] else None,
                "is_open_now": bool(row["is_open_now"]),
                "distance_km": round(float(row["distance_km"]), 2) if row["distance_km"] is not None else None,
                "accepted_payment_methods": {
                    "pay_in_cafe": bool(payment_methods.get("pay_in_cafe")),
                    "hash_global_pass": bool(payment_methods.get("hash_global_pass")),
                    "cafe_specific_pass": bool(payment_methods.get("cafe_specific_pass")),
                },
            })

        next_cursor = None
        if len(rows) > limit and rows_for_response:
            last = rows_for_response[-1]
            next_cursor = VendorService._encode_search_cursor(last["sort_value"], last["vendor_id"], requested_sort)

        response = {
            "cafes": cafes,
            "count": len(cafes),
            "next_cursor": next_cursor,
            "filters": {
                "game_id": params["game_id"],
                "game_name": normalized_game_name or None,
                "min_price": min_price_value,
                "max_price": max_price_value,
                "city": normalized_city or None,
                "pincode": normalized_pincode or None,
                "lat": lat_value,
                "lng": lng_value,
                "radius_km": radius_value,
                "open_now": bool(open_now),
                "limit": limit,
                "sort": requested_sort,
            },
        }
        try:
            redis_client.setex(cache_key, int(os.getenv("CAFE_SEARCH_CACHE_TTL_SECONDS", "60")), json.dumps(response))
        except Exception:
            pass
        return response


    @staticmethod
    def save_image_to_db(vendor_id, image_id, path):
        """
        Save image metadata to the database.
        
        Args:
            vendor_id (int): ID of the vendor associated with the image.
            image_id (str): Google Drive file ID of the uploaded image.
            path (str): Google Drive link path 
        Returns:
            Image: The saved Image object.
        """
        image = Image(
            vendor_id=vendor_id,
            image_id=image_id,
            path=path
        )
        db.session.add(image)
        db.session.commit()
        return image

    @staticmethod
    def get_drive_service():
        """Initialize and return the Google Drive service."""
        credentials = service_account.Credentials.from_service_account_file(
            current_app.config['GOOGLE_APPLICATION_CREDENTIALS'],
            scopes=['https://www.googleapis.com/auth/drive']
        )
        service = build('drive', 'v3', credentials=credentials)
        current_app.logger.debug("Google Drive service initialized.")
        return service

    @staticmethod
    def upload_photo_to_drive(service, photo, vendor_id, cnt):
        """Upload a single photo to Google Drive and return the file link."""
        photo_content = photo.read()
        filename = f"{vendor_id}_{secure_filename(photo.filename)}_{cnt}"
        file_metadata = {
            'name': filename,
            'parents': [current_app.config['GOOGLE_DRIVE_FOLDER_ID']],
            'mimeType': photo.mimetype
        }
        
        # Ensure MediaIoBaseUpload is correctly instantiated
        media = MediaIoBaseUpload(io.BytesIO(photo_content), mimetype=photo.mimetype)

        try:
            uploaded_file = service.files().create(
                body=file_metadata,
                media_body=media,
                fields='id, webViewLink'
            ).execute()
            
            # Log the entire response to check if 'id' is present
            current_app.logger.debug(f"Uploaded file response: {uploaded_file}")
            current_app.logger.info(f"Photo uploaded to Google Drive: {uploaded_file.get('webViewLink')}")
            
            # Save photo metadata in the database
            VendorService.save_image_to_db(
                vendor_id=vendor_id,
                image_id=uploaded_file.get('id'),
                path=uploaded_file.get('webViewLink')
            )
            current_app.logger.debug(f"Upload Completed: {uploaded_file}")
            return uploaded_file.get('webViewLink')
        except Exception as e:
            current_app.logger.error(f"Google Drive upload error for {photo.filename}: {e}")
            raise Exception(f"Failed to upload photo {photo.filename} to Google Drive.")

    @staticmethod
    def upload_photos_to_drive(service, photos, vendor_id):
        """Upload multiple photos to Google Drive and return their file links."""
        photo_links = []
        cnt=0
        for photo in photos:
            link = VendorService.upload_photo_to_drive(service, photo, vendor_id, cnt)
            cnt=cnt+1
            photo_links.append(link)
        return photo_links
    
    @staticmethod
    def create_vendor_slot_table(vendor_id, *, commit=True):
        """Creates a table for tracking daily slot availability for a vendor."""
        table_name = f"VENDOR_{vendor_id}_SLOT"

        # Drop the table if it already exists
        db.session.execute(text(f"DROP TABLE IF EXISTS {table_name}"))

        # Create the table
        sql_create = text(f"""
        CREATE TABLE {table_name} (
            vendor_id INT NOT NULL,
            date DATE NOT NULL,
            slot_id INT NOT NULL,
            is_available BOOLEAN NOT NULL,
            available_slot INT NOT NULL,
            PRIMARY KEY (vendor_id, date, slot_id)
        )
        """)

        db.session.execute(sql_create)
        db.session.commit() if commit else db.session.flush()

        # Populate the table initially with a rolling window (default 60 days).
        seed_days = int(os.getenv("ONBOARD_SLOT_SEED_DAYS", "60"))
        if seed_days < 1:
            seed_days = 60
        start_date = datetime.utcnow().date()
        end_date = start_date + timedelta(days=seed_days)

        VendorService.extend_vendor_slot_window(vendor_id, start_date, end_date)
        db.session.commit() if commit else db.session.flush()

        current_app.logger.info(
            f"Table {table_name} created and populated successfully. seed_days={seed_days}"
        )

    @staticmethod
    def extend_vendor_slot_window(vendor_id, start_date, end_date):
        """
        Extend VENDOR_<id>_SLOT date coverage without deleting existing rows.
        Inserts only missing (date, slot_id) combinations for vendor games.
        """
        table_name = f"VENDOR_{vendor_id}_SLOT"
        # Saved weekday configuration is authoritative. Historical slot templates
        # must never be cross-joined into a newly generated schedule.
        configs = db.session.execute(text("""SELECT day,opening_time,closing_time,slot_duration
            FROM vendor_day_slot_config WHERE vendor_id=:vendor"""), {'vendor':vendor_id}).mappings().all()
        if configs:
            from controllers.controllers import normalize_day_key, parse_time_flexible, _generate_blocks, _apply_slot_rows_for_day
            openings = db.session.execute(text('SELECT day,is_open FROM opening_days WHERE vendor_id=:vendor'),
                {'vendor':vendor_id}).mappings().all()
            # Same rule as hfg-booking's slot reads and the onboarding prefill: a
            # weekday is open unless every opening_days row for it says closed, and a
            # weekday with no row is open. Treating a missing/duplicate row as closed
            # here made each nightly run delete a day the booking API kept serving
            # (and re-creating as unsellable), so that day showed "Full" all day.
            enabled = {}
            for row in openings:
                key = normalize_day_key(row['day'])
                if key:
                    enabled[key] = enabled.get(key, False) or bool(row['is_open'])
            by_day = {normalize_day_key(row['day']): row for row in configs}
            games = AvailableGame.query.filter_by(vendor_id=vendor_id).all()
            # Skip dates whose grid is already complete; daily maintenance must
            # not re-lock and rebuild every slot in the rolling window.
            from datetime import date, time
            inventory = db.session.execute(text(f'''SELECT v.date,s.gaming_type_id,s.start_time,s.end_time,
                    v.is_available,v.available_slot
                FROM {table_name} v JOIN slots s ON s.id=v.slot_id
                WHERE v.vendor_id=:vendor AND v.date BETWEEN :first AND :last'''),
                {'vendor':vendor_id,'first':start_date,'last':end_date}).all()
            existing = {}
            row_counts = {}
            # Dates holding a row that still has free units but is marked unsellable.
            # Every inventory writer keeps is_available=(available_slot > 0), so this
            # only happens when the operating-hours guard blocked a row that is not on
            # the date's allowlist (e.g. re-created by a slot read after a bad rebuild).
            # Rebuilding the date re-allowlists its grid; retired rows stay blocked.
            blocked = set()
            for row in inventory:
                day = row.date if isinstance(row.date,date) else date.fromisoformat(str(row.date))
                start = row.start_time if isinstance(row.start_time,time) else time.fromisoformat(str(row.start_time))
                end = row.end_time if isinstance(row.end_time,time) else time.fromisoformat(str(row.end_time))
                existing.setdefault(day,set()).add((row.gaming_type_id,start,end))
                row_counts[day] = row_counts.get(day,0)+1
                if not row.is_available and int(row.available_slot or 0) > 0:
                    blocked.add(day)
            weekdays = ['mon','tue','wed','thu','fri','sat','sun']
            inserted = 0
            for weekday, key in enumerate(weekdays):
                config = by_day.get(key)
                if not config:
                    continue
                days = []
                cursor = start_date
                while cursor <= end_date:
                    if cursor.weekday() == weekday:
                        days.append(cursor)
                    cursor += timedelta(days=1)
                blocks = _generate_blocks(start_date, parse_time_flexible(config['opening_time']),
                    parse_time_flexible(config['closing_time']), int(config['slot_duration']))
                expected = {(int(game.id),left,right) for game in games if int(game.total_slot or 0)>0
                            for left,right in blocks} if enabled.get(key,True) else set()
                days = [day for day in days if day in blocked or existing.get(day,set()) != expected
                        or row_counts.get(day,0) != len(expected)]
                if not days:
                    continue
                result = _apply_slot_rows_for_day(vendor_id, games, days, blocks, bool(enabled.get(key, True)))
                inserted += result['inserted_rows']
            return inserted

        # Refuse ambiguous historical templates when no saved grid exists.
        ambiguous = db.session.execute(text("""WITH windows AS (
            SELECT s.id,s.gaming_type_id,DATE '2000-01-01'+s.start_time AS start_time,
                DATE '2000-01-01'+s.end_time + CASE WHEN s.end_time<=s.start_time THEN interval '1 day' ELSE interval '0 day' END AS finish
            FROM slots s JOIN available_games ag ON ag.id=s.gaming_type_id
            WHERE ag.vendor_id=:vendor AND s.is_available=TRUE
        ) SELECT EXISTS(SELECT 1 FROM windows a JOIN windows b
            ON a.gaming_type_id=b.gaming_type_id AND a.id<b.id
            AND a.start_time<b.finish AND b.start_time<a.finish)"""), {'vendor':vendor_id}).scalar()
        if ambiguous:
            raise ValueError('Historical slot templates overlap. Save Operating Hours before generating slots.')

        sql_insert = text(f"""
        INSERT INTO {table_name} (vendor_id, date, slot_id, is_available, available_slot)
        SELECT 
            :vendor_id, gs.date::date, s.id, s.is_available, s.available_slot
        FROM 
            (SELECT generate_series(:start_date, :end_date, '1 day'::INTERVAL) AS date) gs
        CROSS JOIN slots s
        WHERE s.is_available = TRUE
          AND s.gaming_type_id IN (SELECT id FROM available_games WHERE vendor_id = :vendor_id)
          AND NOT EXISTS (
              SELECT 1
              FROM {table_name} v
              WHERE v.vendor_id = :vendor_id
                AND v.date = gs.date::date
                AND v.slot_id = s.id
          );
        """)
        result = db.session.execute(
            sql_insert,
            {"start_date": start_date, "end_date": end_date, "vendor_id": vendor_id},
        )
        return int(result.rowcount or 0)

    @staticmethod
    def reconcile_vendor_slot_capacity_window(vendor_id, start_date, end_date):
        """Rebuild dated capacity from bookings and unreleased QR slot claims."""
        table_name = f"VENDOR_{int(vendor_id)}_SLOT"
        params = {"vendor_id":vendor_id, "start_date":start_date, "end_date":end_date}
        # Lock before reading bookings/claims. A separate statement after waiting
        # sees the commits that changed these counters, rather than an old snapshot.
        db.session.execute(text(f"""SELECT slot_id FROM {table_name}
            WHERE vendor_id=:vendor_id AND date BETWEEN :start_date AND :end_date
            ORDER BY date,slot_id FOR UPDATE"""),params).all()
        has_qr_claims = db.session.execute(text("SELECT to_regclass('cafe_slot_reservations')")).scalar()
        qr_units = """COALESCE((SELECT SUM(r.units) FROM cafe_slot_reservations r
            WHERE r.vendor_id=vs.vendor_id AND r.date=vs.date
              AND r.slot_id=vs.slot_id AND r.released_at IS NULL),0)""" if has_qr_claims else "0"
        booking_units = """COALESCE((SELECT SUM(
            CASE WHEN COALESCE(b.squad_details->>'slot_units','') ~ '^[1-9][0-9]*$'
                 THEN (b.squad_details->>'slot_units')::integer
                 WHEN COALESCE(b.squad_details->>'console_group','')='pc'
                      AND COALESCE(b.squad_details->>'player_count','') ~ '^[1-9][0-9]*$'
                 THEN (b.squad_details->>'player_count')::integer ELSE 1 END)
            FROM bookings b
            WHERE b.slot_id=vs.slot_id
              AND lower(COALESCE(b.status,'')) IN
                  ('pending_verified','pending_acceptance','confirmed','checked_in','current','completed','extra')
              AND COALESCE(NULLIF(b.squad_details->>'booked_date','')::date,
                  (SELECT MIN(t.booked_date)::date FROM transactions t WHERE t.booking_id=b.id))=vs.date),0)"""
        remaining = f"GREATEST(cap.max_capacity - {booking_units} - {qr_units},0)"
        result = db.session.execute(text(f"""UPDATE {table_name} vs
            SET available_slot={remaining}, is_available=({remaining} > 0)
            FROM (SELECT s.id slot_id,ag.total_slot max_capacity FROM slots s
                  JOIN available_games ag ON ag.id=s.gaming_type_id
                  WHERE ag.vendor_id=:vendor_id) cap
            WHERE vs.vendor_id=:vendor_id AND vs.date BETWEEN :start_date AND :end_date
              AND vs.slot_id=cap.slot_id"""),params)
        return int(result.rowcount or 0)

    @staticmethod
    def create_vendor_console_availability_table(vendor_id, *, commit=True):
        """Creates a table for tracking console availability for a vendor."""
        table_name = f"VENDOR_{vendor_id}_CONSOLE_AVAILABILITY"
        
        # Drop the table if it already exists
        db.session.execute(text(f"DROP TABLE IF EXISTS {table_name}"))
        
        # ✅ Create the table
        sql_create = text(f"""
            CREATE TABLE {table_name} (
                vendor_id INT NOT NULL,
                console_id INT NOT NULL,
                game_id INT NOT NULL,
                is_available BOOLEAN NOT NULL,
                PRIMARY KEY (vendor_id, console_id)
            )
        """)
        db.session.execute(sql_create)
        
        # ✅ POPULATE: Insert all consoles linked to this vendor into the table
        sql_insert = text(f"""
            INSERT INTO {table_name} (vendor_id, console_id, game_id, is_available)
            SELECT 
                :vendor_id,
                c.id AS console_id,
                ag.id AS game_id,
                TRUE AS is_available
            FROM consoles c
            JOIN available_game_console agc ON agc.console_id = c.id
            JOIN available_games ag ON ag.id = agc.available_game_id
            WHERE c.vendor_id = :vendor_id
        """)
        db.session.execute(sql_insert, {"vendor_id": vendor_id})
        
        db.session.commit() if commit else db.session.flush()
        current_app.logger.info(f"Table {table_name} created and populated successfully.")


    @staticmethod
    def create_vendor_dashboard_table(vendor_id, *, commit=True):
        """Creates a table for tracking vendor dashboard details."""
        table_name = f"VENDOR_{vendor_id}_DASHBOARD"

        # Drop the table if it already exists
        db.session.execute(text(f"DROP TABLE IF EXISTS {table_name}"))

        # Create the table
        sql_create = text(f"""
            CREATE TABLE {table_name} (
                id SERIAL PRIMARY KEY,
                username VARCHAR(255) NOT NULL,
                user_id INT NOT NULL,
                start_time TIME NOT NULL,
                end_time TIME NOT NULL,
                date DATE NOT NULL,
                book_id INT NOT NULL,
                extra_played_time INTERVAL DEFAULT '00:00:00',
                game_id INT NOT NULL,
                game_name VARCHAR(255) NOT NULL,
                console_id INT NOT NULL,
                extra_pay_status BOOLEAN DEFAULT FALSE,
                extra_pay_trans_id VARCHAR(255) NULL,
                status BOOLEAN DEFAULT TRUE,
                book_status VARCHAR(255) NULL
            )
        """)

        db.session.execute(sql_create)
        if db.session.execute(text("SELECT to_regprocedure('cafe_install_console_guards(integer)')")).scalar():
            db.session.execute(text('SELECT cafe_install_console_guards(:vid)'), {'vid':vendor_id})
        db.session.commit() if commit else db.session.flush()

        current_app.logger.info(f"Table {table_name} created successfully.")

    @staticmethod
    def create_vendor_promo_table(vendor_id: int, *, commit=True):
        """Creates a vendor-specific promo detail table."""
        table_name = f"VENDOR_{vendor_id}_PROMO_DETAIL"

        # Drop the table if it already exists (optional)
        db.session.execute(text(f"DROP TABLE IF EXISTS {table_name}"))

        # Create the table with relevant fields
        sql_create = text(f"""
            CREATE TABLE {table_name} (
                id SERIAL PRIMARY KEY,
                booking_id INT NOT NULL,
                transaction_id INT NOT NULL,
                promo_code VARCHAR(50),
                discount_applied FLOAT,
                actual_price FLOAT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        db.session.execute(sql_create)
        db.session.commit() if commit else db.session.flush()
        current_app.logger.info(f"Table {table_name} created successfully.")
        
    @staticmethod
    def get_payment_methods_for_vendors(vendor_ids):
        """
        OPTIMIZED: Fetch payment methods for ALL vendors in a single query.
        Previously did 2 DB queries per vendor (N+1 problem).
        Now does exactly 1 query regardless of how many vendors.
        """
        try:
            if not vendor_ids:
                return {}

            # Single batch query for all vendors at once
            results = db.session.query(
                PaymentVendorMap.vendor_id,
                PaymentMethod.method_name
            ).join(
                PaymentMethod
            ).filter(
                PaymentVendorMap.vendor_id.in_(vendor_ids)
            ).all()

            # Pre-fill all vendors with False defaults
            payment_methods_map = {
                vendor_id: {
                    "pay_in_cafe": False,
                    "hash_global_pass": False,
                    "cafe_specific_pass": False,
                    "Pay at Cafe": False,
                    "Hash": False,
                }
                for vendor_id in vendor_ids
            }

            # Set True only for what actually exists in DB
            for row in results:
                if row.vendor_id in payment_methods_map:
                    normalized = VendorService._normalize_payment_method_name(row.method_name)
                    if normalized:
                        payment_methods_map[row.vendor_id][normalized] = True

            # Keep legacy aliases for compatibility with older clients.
            for vendor_id in vendor_ids:
                vendor_methods = payment_methods_map[vendor_id]
                vendor_methods["Pay at Cafe"] = bool(vendor_methods["pay_in_cafe"])
                vendor_methods["Hash"] = bool(vendor_methods["hash_global_pass"] or vendor_methods["cafe_specific_pass"])

            current_app.logger.info(f"Payment methods fetched for {len(vendor_ids)} vendors in 1 query.")
            return payment_methods_map

        except Exception as e:
            current_app.logger.error(f"Error in get_payment_methods_for_vendors: {e}")
            import traceback
            current_app.logger.error(traceback.format_exc())
            return {
                vendor_id: {
                    "pay_in_cafe": False,
                    "hash_global_pass": False,
                    "cafe_specific_pass": False,
                    "Pay at Cafe": False,
                    "Hash": False,
                }
                for vendor_id in vendor_ids
            }

    
    
    @staticmethod
    def send_welcome_email(vendor, password, email, pin_code, parent_email=None, activated=False):
        """Send standardized onboarding email with vendor credentials."""
        try:
            html_body = VendorService.build_welcome_email_html(vendor, password, email, pin_code, parent_email, activated)
            text_body = VendorService.build_welcome_email_text(vendor, password, email, pin_code, parent_email, activated)
            msg = Message(
                subject=f"Welcome to Hash For Gamers | {vendor.cafe_name}",
                sender=current_app.config.get('MAIL_DEFAULT_SENDER', 'noreply@hashforgamers.com'),
                recipients=[email]
            )
            msg.body = text_body
            msg.html = build_hfg_email_html(
                subject=msg.subject,
                content_html=html_body,
                preview_text=f"Your cafe {vendor.cafe_name} onboarding is complete.",
                heading="Your cafe is ready" if activated else "Welcome to Hash",
            )
            # Complete dispatch before reporting delivery; daemon threads can be lost
            # when a worker restarts after the onboarding response.
            mail.send(msg)
            current_app.logger.info("Welcome email sent for vendor %s", vendor.id)
            return True
        except Exception:
            current_app.logger.exception("Welcome email delivery failed for vendor %s", vendor.id)
            return False

    @staticmethod
    def build_welcome_email_text(vendor, password, email, pin_code, parent_email=None, activated=False):
        dashboard_url = (os.getenv("SELF_ONBOARD_DASHBOARD_URL") or os.getenv("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com").rstrip("/")
        password_line = (
            f"Password: {password}"
            if password
            else "Password: Use your existing password. If forgotten, reset from login."
        )

        lines = [
            "Welcome to Hash For Gamers",
            "",
            f"Hello {vendor.owner_name},",
            "",
            f"Your cafe '{vendor.cafe_name}' has been onboarded successfully.",
            "",
            "Your dashboard access",
            f"Login Email: {email}",
            password_line,
            f"Vendor PIN: {pin_code}",
            "",
            f"Dashboard: {dashboard_url}",
            f"Vendor ID: {vendor.id}",
            "Status: Active" if activated else "Status: Pending Verification",
            "Sign in, select your cafe, and enter the Vendor PIN. Open Subscription to choose and buy a plan." if activated else "We will notify you when verification is complete.",
        ]
        if parent_email and parent_email != email:
            lines.append(f"Parent Account Email: {parent_email}")
        lines.extend([
            "",
            "Please keep credentials confidential.",
            "If you did not request this onboarding, contact Hash support immediately.",
            "",
            "The Hash For Gamers team"
        ])
        return "\n".join(lines)

    @staticmethod
    def build_welcome_email_html(vendor, password, email, pin_code, parent_email=None, activated=False):
        """Build welcome email content fragment (wrapped by shared HFG template)."""
        dashboard_url = (os.getenv("SELF_ONBOARD_DASHBOARD_URL") or os.getenv("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com").rstrip("/")
        credentials = [
            ("Login email", email),
            ("Password", password or "Use your existing password. If forgotten, reset from login."),
            ("Cafe PIN", pin_code),
        ]
        if parent_email and parent_email != email:
            credentials.append(("Parent account email", parent_email))
        rows = "".join(
            f'<tr><td style="padding:12px 16px;color:#e5e7eb;">'
            f'<div style="font-size:12px;line-height:1.5;color:#b8c5d6;">{html.escape(label)}</div>'
            f'<div style="margin-top:3px;font-size:17px;line-height:1.5;font-weight:700;'
            f'color:#f8fafc;word-break:break-word;overflow-wrap:anywhere;">{html.escape(str(value))}</div>'
            f'</td></tr>' for label, value in credentials
        )
        status = "Active" if activated else "Pending verification"
        next_step = (
            "Sign in with these details, select your cafe, and enter your cafe PIN. "
            "Then open Subscription to choose and buy your plan."
            if activated else "Your account is created. We will notify you when verification is complete."
        )
        return f"""
<p style="margin:0 0 12px;color:#e5e7eb;">Hello <strong>{html.escape(str(vendor.owner_name))}</strong>,</p>
<p style="margin:0 0 16px;color:#e5e7eb;">Welcome to Hash. <strong>{html.escape(str(vendor.cafe_name))}</strong> has been onboarded successfully.</p>
<p style="margin:0 0 20px;font-size:14px;color:#b8c5d6;">Cafe #{vendor.id} &nbsp;·&nbsp; {status}</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="#162235" style="table-layout:fixed;background-color:#162235;border:1px solid #334155;border-radius:10px;">
{rows}
</table>
<p style="margin:20px 0;color:#e5e7eb;font-size:15px;line-height:1.6;">{next_step}</p>
<table role="presentation" cellpadding="0" cellspacing="0" width="100%">
<tr><td align="center" bgcolor="#2563eb" style="background-color:#2563eb;border-radius:8px;">
<a href="{html.escape(dashboard_url, quote=True)}" style="display:block;padding:14px 20px;font-size:16px;line-height:1.5;font-weight:700;color:#ffffff;text-decoration:none;">Sign in to dashboard</a>
</td></tr>
</table>
<p style="margin:20px 0 0;font-size:12px;line-height:1.6;color:#b8c5d6;">Keep your password and cafe PIN private. If you did not request this onboarding, contact Hash support.</p>
"""

      
    @staticmethod
    def send_deboard_notification(vendor_id):
        """Fetch vendor info and send a deboard warning email."""
        current_app.logger.info(f"Sending deboard notification for vendor ID: {vendor_id}")

        vendor = Vendor.query.get(vendor_id)
        if not vendor:
            raise ValueError(f"No vendor found with ID {vendor_id}")

        # Resolve email — account first, then contact_info fallback
        email = None
        if vendor.account and vendor.account.email:
            email = vendor.account.email
        else:
            contact = ContactInfo.query.filter_by(
                parent_id=vendor_id, parent_type="vendor"
            ).first()
            if contact and contact.email:
                email = contact.email

        if not email:
            raise ValueError(f"No email address found for vendor {vendor_id}")

        owner_name = vendor.owner_name or "Vendor"
        cafe_name  = vendor.cafe_name  or f"Vendor #{vendor_id}"

        html_body = VendorService._build_deboard_email_html(owner_name, cafe_name, vendor_id)

        msg = Message(
            subject=f"Important Notice: Your Cafe Account — {cafe_name}",
            sender=current_app.config.get('MAIL_DEFAULT_SENDER', 'noreply@hashforgamers.com'),
            recipients=[email]
        )
        msg.html = build_hfg_email_html(
            subject=msg.subject,
            content_html=html_body,
            preview_text=f"Important account notice for {cafe_name}",
        )

        mail.send(msg)
        current_app.logger.info(f"Deboard notification sent to {email} for vendor {vendor_id}")

        return {
            'success': True,
            'message': f'Notification sent to {email}',
            'vendor_id': vendor_id,
            'cafe_name': cafe_name
        }

    @staticmethod
    def _build_deboard_email_html(owner_name: str, cafe_name: str, vendor_id: int) -> str:
        """Build deboard warning content fragment (wrapped by shared HFG template)."""

        deletion_items = [
            "All bookings, transactions &amp; payment records",
            "Session schedules, games &amp; console assignments",
            "Cafe passes &amp; user passes",
            "Amenities, opening days &amp; timing configuration",
            "Uploaded documents &amp; business registration",
            "Cafe settings and associated account data",
        ]

        deletion_rows = "".join([
            f"""
                <tr>
                  <td style="padding:6px 0;border-bottom:1px solid #1a1a1a;">
                    <span style="color:#ff4444;margin-right:10px;">&#10005;</span>
                    <span style="color:#aaaaaa;font-size:13px;">{item}</span>
                  </td>
                </tr>"""
            for item in deletion_items
        ])

        return f"""
<p style="margin:0 0 10px 0;color:#e5e7eb;">
  Dear <strong>{html.escape(str(owner_name))}</strong>,
</p>
<p style="margin:0 0 12px 0;color:#cbd5e1;line-height:1.7;">
  We are reaching out regarding your gaming cafe <strong>{html.escape(str(cafe_name))}</strong> (ID: #{vendor_id}).
</p>
<div style="border:1px solid #7f1d1d;background:#2b0b10;border-radius:8px;padding:14px;margin:0 0 16px 0;">
  <div style="font-size:12px;letter-spacing:.05em;text-transform:uppercase;color:#fca5a5;font-weight:700;margin-bottom:6px;">
    Account Notice
  </div>
  <div style="color:#fecaca;line-height:1.65;">
    Your cafe account is flagged for removal from the Hash For Gamers platform. Associated data will be permanently deleted.
  </div>
</div>
<div style="font-size:13px;font-weight:700;color:#22c55e;margin:0 0 8px 0;">What will be removed</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #1e2a44;border-radius:10px;background:#08142c;margin-bottom:14px;">
  {deletion_rows}
</table>
<p style="margin:0 0 12px 0;color:#cbd5e1;line-height:1.7;">
  If you believe this is an error, contact our support team immediately.
</p>
<a href="mailto:support@hashforgamers.co.in" style="display:inline-block;background:#7f1d1d;color:#fee2e2;text-decoration:none;padding:10px 14px;border-radius:8px;font-size:14px;font-weight:700;">
  Contact Support
</a>
<p style="margin:14px 0 0 0;color:#94a3b8;font-size:12px;line-height:1.6;">
  If you have questions about this change, contact Hash For Gamers support.
</p>
"""
