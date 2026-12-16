"""
Appointment Recommendation Engine
Analyzes TCN predictions to recommend optimal slots with congestion categorization
"""

import numpy as np
import os
from datetime import datetime, timedelta
from typing import List, Dict, Tuple
import logging

# Set random seeds for deterministic predictions
os.environ['PYTHONHASHSEED'] = '0'
np.random.seed(42)

SchedulingPredictor = None
_SCHEDULING_AVAILABLE = None


def get_scheduling_predictor():
    """Load TensorFlow scheduling support only when recommendations are requested."""
    global SchedulingPredictor, _SCHEDULING_AVAILABLE
    if _SCHEDULING_AVAILABLE is None:
        try:
            from scheduling_model import SchedulingPredictor as predictor_class
            SchedulingPredictor = predictor_class
            _SCHEDULING_AVAILABLE = True
        except Exception as e:  # TensorFlow or model deps unavailable
            _SCHEDULING_AVAILABLE = False
            logging.getLogger(__name__).warning(
                f"SchedulingPredictor unavailable ({e}). Appointment recommendations will use mock predictions."
            )
    return SchedulingPredictor

logger = logging.getLogger(__name__)


class CongestionCategory:
    """Wait-time bands for scheduling guidance, plus a separate charter-compliance flag.

    TWO SCHEMES ARE IN PLAY AND THEY MUST NOT BE MIXED IN ONE LABEL.

    1. SCHEDULING BANDS (what `categorize` returns). These are the empirical
       tertiles of slot-level mean waiting time on the hospital's own corrected
       record, computed on the training partition alone and fixed before any model
       was evaluated: 1,768 s (29.5 min) and 2,510 s (41.8 min). They describe where
       a time window sits within THIS hospital's distribution, so they split the
       bookable slots roughly evenly (32.6 / 34.5 / 33.0 per cent) and therefore
       leave the recommender something to recommend.

    2. CHARTER COMPLIANCE (`charter_status`). The 15- and 30-minute cut-points encode
       two published commitments in the Citizen's Service Delivery Charter: specialist
       outpatient consultation within 15 minutes, non-emergency triage within 30
       minutes. These are normative, not distributional. On the corrected record
       66.1% of bookable windows breach the 30-minute standard and 93.3% breach the
       15-minute standard, so an interface that banded slots this way would mark two
       thirds of its own offering "High" and could not function as a recommender.
       That is a compliance finding about the hospital, not a defect of the scheme.

    This interface previously used the charter cut-points as its scheduling bands,
    which conflated the two: on a representative day it labelled 16 of 16 offered
    slots "Low", a uniform answer that tells a patient nothing about choosing between
    them. Scheduling now uses scheme 1; compliance is reported alongside, under its
    own name, and takes no part in ranking.
    """

    # Scheduling bands: tertiles of the corrected training partition (minutes)
    TERTILE_LOW_MAX = 29.5
    TERTILE_MODERATE_MAX = 41.8

    # Charter commitments (minutes)
    CHARTER_CONSULTATION = 15
    CHARTER_TRIAGE = 30

    LOW = {
        'level': 'Low',
        'color': '\U0001F7E2',
        'emoji': '\u2705',
        'description': 'Quieter than two thirds of this hospital\'s time windows (<=29.5 min)',
        'threshold_max': TERTILE_LOW_MAX
    }
    MODERATE = {
        'level': 'Moderate',
        'color': '\U0001F7E1',
        'emoji': '\u26A0\uFE0F',
        'description': 'Typical for this hospital (29.5-41.8 min)',
        'threshold_min': TERTILE_LOW_MAX,
        'threshold_max': TERTILE_MODERATE_MAX
    }
    HIGH = {
        'level': 'High',
        'color': '\U0001F534',
        'emoji': '\u274C',
        'description': 'Busier than two thirds of this hospital\'s time windows (>41.8 min)',
        'threshold_min': TERTILE_MODERATE_MAX
    }

    @staticmethod
    def categorize(wait_time: float) -> Dict:
        """Scheduling band: where this window sits in the hospital's own distribution."""
        if wait_time <= CongestionCategory.TERTILE_LOW_MAX:
            return CongestionCategory.LOW
        elif wait_time <= CongestionCategory.TERTILE_MODERATE_MAX:
            return CongestionCategory.MODERATE
        else:
            return CongestionCategory.HIGH

    @staticmethod
    def charter_status(wait_time: float) -> Dict:
        """Compliance against the published service charter. Reported, never used to rank."""
        if wait_time <= CongestionCategory.CHARTER_CONSULTATION:
            return {'status': 'Meets', 'icon': '\u2713',
                    'text': 'meets the 15-min consultation standard'}
        elif wait_time <= CongestionCategory.CHARTER_TRIAGE:
            return {'status': 'Triage only', 'icon': '\u2013',
                    'text': 'within the 30-min triage standard'}
        else:
            return {'status': 'Breaches', 'icon': '\u2717',
                    'text': 'breaches the 30-min triage standard'}


class AppointmentRecommender:
    """
    Intelligent appointment slot recommender using TCN predictions
    """

    def _filter_available_slots(self, appointment_type: str, date: datetime, slots: List[Dict]) -> List[Dict]:
        """Remove times that are already booked from a recommendation list."""
        try:
            from appointments_db import check_conflict
        except Exception:
            return slots

        available_slots = []
        for slot in slots:
            slot_dt = slot.get('datetime')
            if isinstance(slot_dt, str):
                slot_dt = datetime.fromisoformat(slot_dt)
            elif slot_dt is None:
                try:
                    time_value = slot.get('time', '09:00')
                    hour, minute = [int(part) for part in time_value.split(':')]
                    slot_dt = datetime.combine(date.date(), datetime.min.time()).replace(hour=hour, minute=minute)
                except Exception:
                    continue

            if not check_conflict(slot_dt.isoformat(), duration_minutes=30):
                available_slots.append(slot)

        return available_slots
    
    def __init__(self, model_path: str = "models/tcn_scheduling_model.h5"):
        """Initialize with TCN scheduling model"""
        predictor_class = get_scheduling_predictor()
        if predictor_class is None:
            self.predictor = None
            self.model_loaded = False
            logger.warning("Scheduling model dependencies unavailable. Using mock predictions.")
            return
        try:
            self.predictor = predictor_class(
                model_path=model_path,
                framework='tensorflow'
            )
            self.model_loaded = True
            logger.info("Appointment recommender initialized with TCN model")
        except Exception as e:
            logger.warning(f"Could not load TCN model: {str(e)}. Using mock predictions.")
            self.predictor = None
            self.model_loaded = False
    
    def get_batch_predictions(
        self,
        appointment_type: str,
        date: datetime,
        time_slots: List[datetime] = None,
        interval_minutes: int = 30
    ) -> List[Dict]:
        """
        Get predictions for batch of time slots in a single day
        
        Args:
            appointment_type: Type of appointment
            date: Date to predict for
            time_slots: Specific times to predict (if None, generates 30-min intervals)
            interval_minutes: Interval between generated slots
        
        Returns:
            List of slots with predictions and categorization
        """
        if time_slots is None:
            # Generate 30-min intervals from 9 AM to 5 PM
            time_slots = []
            current = datetime.combine(date.date(), datetime.min.time()).replace(hour=9)
            end = datetime.combine(date.date(), datetime.min.time()).replace(hour=17)
            
            while current < end:
                time_slots.append(current)
                current += timedelta(minutes=interval_minutes)
        
        # Get predictions
        predictions = []
        for slot_time in time_slots:
            if self.model_loaded and self.predictor:
                wait_time, confidence = self.predictor.predict_waiting_time(appointment_type, slot_time)
            else:
                # Use mock predictions if model not available
                wait_time = np.random.uniform(5, 30)
                confidence = 0.75
            
            congestion = CongestionCategory.categorize(wait_time)
            
            predictions.append({
                'time': slot_time.strftime('%H:%M'),
                'datetime': slot_time,
                'predicted_wait_minutes': round(wait_time, 1),
                'confidence': round(confidence, 2),
                'congestion_level': congestion['level'],
                'congestion_color': congestion['color'],
                'congestion_emoji': congestion['emoji'],
                'description': congestion['description']
            })
        
        return predictions
    
    def recommend_optimal_slots(
        self,
        appointment_type: str,
        date: datetime,
        num_recommendations: int = 5
    ) -> Tuple[List[Dict], Dict]:
        """
        Recommend optimal slots (lowest TAT) with alternatives
        
        Args:
            appointment_type: Type of appointment
            date: Date for appointment
            num_recommendations: Number of top recommendations
        
        Returns:
            Tuple of (recommended_slots, analytics)
        """
        # Get batch predictions
        batch = self.get_batch_predictions(appointment_type, date)
        
        # Sort by wait time
        sorted_slots = sorted(batch, key=lambda x: x['predicted_wait_minutes'])
        
        # Get recommendations and remove already booked times from the recommendations.
        recommended = sorted_slots[:num_recommendations]
        recommended = self._filter_available_slots(appointment_type, date, recommended)

        if not recommended:
            # No free slots. Return an empty list and clear analytics for the caller to handle.
            return [], {
                'total_slots': 0,
                'avg_wait_time': 0,
                'min_wait_time': 0,
                'max_wait_time': 0,
                'std_dev': 0,
                'low_congestion_slots': 0,
                'moderate_congestion_slots': 0,
                'high_congestion_slots': 0,
                'availability_score': 0
            }
        
        # Analyze congestion distribution
        analytics = self._analyze_batch(batch)
        
        return recommended, analytics
    
    def suggest_alternatives(
        self,
        appointment_type: str,
        preferred_datetime: datetime,
        num_alternatives: int = 3,
        max_wait_preference: float = None
    ) -> Dict:
        """
        If user selects a congested slot, suggest better alternatives
        
        Args:
            appointment_type: Type of appointment
            preferred_datetime: User's preferred time
            num_alternatives: Number of alternatives to suggest
            max_wait_preference: Max wait time user is willing to accept
        
        Returns:
            Dict with preferred slot analysis and alternatives
        """
        # Analyze preferred slot
        preferred_wait, preferred_conf = self.predictor.predict_waiting_time(
            appointment_type, preferred_datetime
        )
        preferred_congestion = CongestionCategory.categorize(preferred_wait)
        
        result = {
            'preferred': {
                'time': preferred_datetime.strftime('%H:%M'),
                'predicted_wait_minutes': round(preferred_wait, 1),
                'confidence': round(preferred_conf, 2),
                'congestion_level': preferred_congestion['level'],
                'congestion_emoji': preferred_congestion['emoji']
            },
            'recommendation': None,
            'alternatives': []
        }
        
        # If preferred is already low congestion, accept it
        if preferred_congestion['level'] == 'Low':
            result['recommendation'] = 'ACCEPT'
            result['message'] = "Great choice! This time has low congestion."
            return result
        
        # Get batch predictions for the day
        batch = self.get_batch_predictions(appointment_type, preferred_datetime)
        
        # Filter by congestion preference
        if max_wait_preference:
            better_slots = [s for s in batch if s['predicted_wait_minutes'] <= max_wait_preference]
        else:
            # Show low congestion slots
            better_slots = [s for s in batch if s['congestion_level'] == 'Low']
        
        # Sort by wait time
        better_slots = sorted(better_slots, key=lambda x: x['predicted_wait_minutes'])
        
        result['alternatives'] = better_slots[:num_alternatives]
        
        if result['alternatives']:
            best_alt = result['alternatives'][0]
            result['recommendation'] = 'SUGGEST_ALTERNATIVE'
            result['message'] = (
                f"Your preferred time has {preferred_congestion['level']} congestion "
                f"({preferred_wait:.0f} min wait). We recommend {best_alt['time']} "
                f"({best_alt['predicted_wait_minutes']:.0f} min wait) instead."
            )
        else:
            result['recommendation'] = 'NO_BETTER_OPTION'
            result['message'] = (
                f"No better options available. Your preferred time has "
                f"{preferred_wait:.0f} min predicted wait."
            )
        
        return result
    
    def get_least_busy_slots(
        self,
        appointment_type: str,
        date: datetime,
        num_slots: int = 5
    ) -> List[Dict]:
        """Get unbooked slots with lowest predicted waiting times."""
        batch = self.get_batch_predictions(appointment_type, date)
        sorted_slots = sorted(batch, key=lambda x: x['predicted_wait_minutes'])
        return self._filter_available_slots(appointment_type, date, sorted_slots)[:num_slots]
    
    def get_busiest_slots(
        self,
        appointment_type: str,
        date: datetime,
        num_slots: int = 5
    ) -> List[Dict]:
        """Get unbooked slots with highest predicted waiting times (to avoid)."""
        batch = self.get_batch_predictions(appointment_type, date)
        sorted_slots = sorted(batch, key=lambda x: x['predicted_wait_minutes'], reverse=True)
        return self._filter_available_slots(appointment_type, date, sorted_slots)[:num_slots]
    
    def _analyze_batch(self, batch: List[Dict]) -> Dict:
        """Analyze congestion statistics for batch of slots"""
        waits = [s['predicted_wait_minutes'] for s in batch]
        
        low_congestion = [s for s in batch if s['congestion_level'] == 'Low']
        moderate = [s for s in batch if s['congestion_level'] == 'Moderate']
        high = [s for s in batch if s['congestion_level'] == 'High']
        
        return {
            'total_slots': len(batch),
            'avg_wait_time': round(np.mean(waits), 1),
            'min_wait_time': round(np.min(waits), 1),
            'max_wait_time': round(np.max(waits), 1),
            'std_dev': round(np.std(waits), 1),
            'low_congestion_slots': len(low_congestion),
            'moderate_congestion_slots': len(moderate),
            'high_congestion_slots': len(high),
            'availability_score': round((len(low_congestion) / len(batch)) * 100, 1)
        }
    
    def generate_slot_display(self, slots: List[Dict]) -> str:
        """Generate formatted display of recommended slots"""
        display = "📅 **Recommended Appointment Slots:**\n\n"
        
        for i, slot in enumerate(slots, 1):
            display += (
                f"{i}. {slot['congestion_emoji']} **{slot['time']}** - "
                f"{slot['congestion_color']} {slot['congestion_level']}\n"
                f"   ⏱️ Est. wait: {slot['predicted_wait_minutes']:.0f} min "
                f"(confidence: {slot['confidence']*100:.0f}%)\n\n"
            )
        
        return display


# Global recommender instance
_recommender = None


def get_recommender() -> AppointmentRecommender:
    """Get or create singleton recommender instance"""
    global _recommender
    if _recommender is None:
        _recommender = AppointmentRecommender()
    return _recommender
