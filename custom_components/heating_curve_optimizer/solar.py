"""Solar geometry, PV production and solar gain through windows."""

from __future__ import annotations

import math
from datetime import datetime
from itertools import pairwise


def _solar_position(
    dt_utc: datetime, latitude: float, longitude: float
) -> tuple[float, float]:
    """Return (elevation_deg, azimuth_deg from North clockwise) for the sun.

    Uses Spencer (1971) declination and a simplified equation of time.
    Accuracy: ~0.5° for latitudes 30–70°N, sufficient for hourly PV modelling.
    """
    day_of_year = dt_utc.timetuple().tm_yday
    hour_utc = dt_utc.hour + dt_utc.minute / 60.0

    # Solar declination (degrees)
    declination = 23.45 * math.sin(math.radians(360.0 / 365.0 * (day_of_year - 81)))

    # Equation of time (minutes)
    b_rad = math.radians(360.0 / 365.0 * (day_of_year - 81))
    eot_min = (
        9.87 * math.sin(2 * b_rad) - 7.53 * math.cos(b_rad) - 1.5 * math.sin(b_rad)
    )

    # Solar time and hour angle
    solar_time = hour_utc + longitude / 15.0 + eot_min / 60.0
    # Degrees in [-180, 180); negative = morning. Far from Greenwich the UTC
    # hour puts the raw angle a full turn off, which swapped east and west.
    hour_angle = ((solar_time - 12.0) * 15.0 + 180.0) % 360.0 - 180.0

    lat_rad = math.radians(latitude)
    dec_rad = math.radians(declination)
    ha_rad = math.radians(hour_angle)

    sin_elev = math.sin(lat_rad) * math.sin(dec_rad) + math.cos(lat_rad) * math.cos(
        dec_rad
    ) * math.cos(ha_rad)
    elevation_deg = math.degrees(math.asin(max(-1.0, min(1.0, sin_elev))))

    cos_elev = math.cos(math.radians(elevation_deg))
    if cos_elev < 1e-6:
        return elevation_deg, 180.0  # sun at zenith — azimuth undefined

    cos_az = (
        math.sin(dec_rad) - math.sin(math.radians(elevation_deg)) * math.sin(lat_rad)
    ) / (cos_elev * math.cos(lat_rad))
    azimuth_deg = math.degrees(math.acos(max(-1.0, min(1.0, cos_az))))
    if hour_angle > 0:  # afternoon: sun is in the west
        azimuth_deg = 360.0 - azimuth_deg

    return elevation_deg, azimuth_deg


def _poa_irradiance(
    ghi: float,
    dni: float,
    diffuse: float,
    sun_elevation_deg: float,
    sun_azimuth_deg: float,
    tilt_deg: float,
    panel_azimuth_deg: float,
    albedo: float = 0.2,  # DEFAULT_GROUND_ALBEDO
) -> float:
    """Compute Plane of Array (POA) irradiance using the isotropic diffuse model.

    POA = beam_direct + isotropic_diffuse + ground_reflected

    Args:
        ghi: Global Horizontal Irradiance (W/m²)
        dni: Direct Normal Irradiance (W/m²)
        diffuse: Diffuse Horizontal Irradiance (W/m²)
        sun_elevation_deg: Solar elevation above horizon (degrees)
        sun_azimuth_deg: Solar azimuth from North, clockwise (degrees)
        tilt_deg: Panel tilt from horizontal (degrees)
        panel_azimuth_deg: Panel azimuth from North, clockwise (degrees; 180 = south)
        albedo: Ground reflectance (default 0.2 for grass/concrete)

    Returns:
        POA irradiance in W/m²
    """
    if sun_elevation_deg <= 0:
        return 0.0

    tilt_rad = math.radians(tilt_deg)
    zenith_rad = math.radians(90.0 - sun_elevation_deg)
    delta_az_rad = math.radians(sun_azimuth_deg - panel_azimuth_deg)

    # Angle of incidence on the tilted surface
    cos_aoi = max(
        0.0,
        math.cos(zenith_rad) * math.cos(tilt_rad)
        + math.sin(zenith_rad) * math.sin(tilt_rad) * math.cos(delta_az_rad),
    )

    beam_poa = dni * cos_aoi
    diffuse_poa = diffuse * (1.0 + math.cos(tilt_rad)) / 2.0
    reflected_poa = ghi * albedo * (1.0 - math.cos(tilt_rad)) / 2.0

    return max(0.0, beam_poa + diffuse_poa + reflected_poa)


def calculate_pv_forecast(
    solar_radiation_wm2: list[float],
    peak_power_kwp: float,
    orientation_deg: float = 180,  # 180 = south
    tilt_deg: float = 35,
    efficiency_factor: float = 0.85,
    dni_forecast: list[float] | None = None,
    diffuse_forecast: list[float] | None = None,
    timestamps_utc: list[datetime] | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    ground_albedo: float = 0.2,
) -> list[float]:
    """Calculate PV production forecast from solar radiation.

    When dni_forecast, diffuse_forecast, timestamps_utc, latitude, and longitude
    are all provided, uses a proper Plane-of-Array (POA) transposition model with
    real solar geometry. This correctly accounts for the panel tilt and orientation
    relative to the sun's position, which can increase estimated yield by 30–50%
    compared to using Global Horizontal Irradiance (GHI) alone in winter/spring.

    Falls back to a simplified GHI-based model when any of the above are missing.

    Args:
        solar_radiation_wm2: GHI forecast in W/m²
        peak_power_kwp: PV system peak power in kWp
        orientation_deg: Panel azimuth from North, clockwise (180 = south)
        tilt_deg: Panel tilt from horizontal (degrees)
        efficiency_factor: System efficiency (inverter, wiring, soiling, etc.)
        dni_forecast: Direct Normal Irradiance forecast in W/m² (optional)
        diffuse_forecast: Diffuse Horizontal Irradiance in W/m² (optional)
        timestamps_utc: UTC datetime for each forecast hour (optional)
        latitude: Site latitude in degrees (optional)
        longitude: Site longitude in degrees (optional)

    Returns:
        PV production forecast in kW
    """
    if peak_power_kwp <= 0:
        return [0.0] * len(solar_radiation_wm2)

    use_poa = (
        dni_forecast is not None
        and diffuse_forecast is not None
        and timestamps_utc is not None
        and latitude is not None
        and longitude is not None
    )

    if use_poa:
        assert dni_forecast is not None
        assert diffuse_forecast is not None
        assert timestamps_utc is not None
        assert latitude is not None
        assert longitude is not None
        forecast = []
        for i, ghi in enumerate(solar_radiation_wm2):
            if (
                i >= len(timestamps_utc)
                or i >= len(dni_forecast)
                or i >= len(diffuse_forecast)
            ):
                forecast.append(0.0)
                continue
            # Use midpoint of the hour for representative solar position
            dt_mid = timestamps_utc[i].replace(minute=30, second=0, microsecond=0)
            elev, azim = _solar_position(dt_mid, latitude, longitude)
            poa = _poa_irradiance(
                ghi,
                dni_forecast[i],
                diffuse_forecast[i],
                elev,
                azim,
                tilt_deg,
                orientation_deg,
                albedo=ground_albedo,
            )
            power_kw = poa / 1000.0 * peak_power_kwp * efficiency_factor
            forecast.append(max(0.0, power_kw))
        return forecast

    # Fallback: simplified GHI-based model
    orientation_factor = 1.0
    if orientation_deg < 135 or orientation_deg > 225:
        deviation = min(abs(orientation_deg - 180), abs(orientation_deg - 180 + 360))
        orientation_factor = max(0.5, 1.0 - deviation / 180)

    # Clamped: the linear penalty goes negative past 135° of tilt, which would
    # turn the fallback estimate into negative production. The UI cannot reach
    # that, but this function is public and also serves the diagnostics path.
    tilt_factor = max(0.1, 1.0 - abs(tilt_deg - 35) * 0.01)

    forecast = []
    for radiation in solar_radiation_wm2:
        power_kw = (
            radiation
            / 1000
            * peak_power_kwp
            * orientation_factor
            * tilt_factor
            * efficiency_factor
        )
        forecast.append(max(0.0, power_kw))

    return forecast


# Window orientations as azimuth from North, clockwise.
WINDOW_AZIMUTH_DEG = {"east": 90.0, "south": 180.0, "west": 270.0}


# Typical glazing (U-value in W/(m²·K), solar heat gain coefficient): triple,
# coated double (HR++), plain double and single glass.
_GLAZING_SHGC = ((0.5, 0.45), (0.8, 0.5), (1.2, 0.62), (2.8, 0.75), (5.8, 0.85))


def window_shgc(glass_u_value: float) -> float:
    """Solar heat gain coefficient estimated from the glazing U-value.

    Better-insulating glazing (more panes, coatings) lets through less
    solar heat. Interpolated between typical glazing types.
    """
    if glass_u_value <= _GLAZING_SHGC[0][0]:
        return _GLAZING_SHGC[0][1]
    for (u0, g0), (u1, g1) in pairwise(_GLAZING_SHGC):
        if glass_u_value <= u1:
            return g0 + (g1 - g0) * (glass_u_value - u0) / (u1 - u0)
    return _GLAZING_SHGC[-1][1]


def calculate_window_solar_gain(
    ghi_forecast: list[float],
    glass_m2: dict[str, float],
    glass_u_value: float,
    *,
    dni_forecast: list[float] | None = None,
    diffuse_forecast: list[float] | None = None,
    timestamps_utc: list[datetime] | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    shgc_override: float | None = None,
    ground_albedo: float = 0.2,
) -> list[float]:
    """Solar heat gain through vertical windows, in kW per forecast hour.

    Uses the same plane-of-array transposition as the PV forecast (windows
    are 90° tilted surfaces) when DNI/diffuse and solar geometry are
    available, so low winter sun on a south façade is not underestimated.
    Falls back to fixed orientation factors on the horizontal irradiance.
    """
    shgc = shgc_override if shgc_override is not None else window_shgc(glass_u_value)
    areas = {k: max(0.0, float(v)) for k, v in glass_m2.items()}
    if not ghi_forecast or sum(areas.values()) <= 0:
        return [0.0] * len(ghi_forecast)

    use_poa = (
        dni_forecast is not None
        and diffuse_forecast is not None
        and timestamps_utc is not None
        and latitude is not None
        and longitude is not None
    )
    fallback_factor = {"east": 0.6, "south": 1.0, "west": 0.6}

    result: list[float] = []
    for i, ghi in enumerate(ghi_forecast):
        gain_w = 0.0
        if (
            use_poa
            and dni_forecast is not None
            and diffuse_forecast is not None
            and timestamps_utc is not None
            and latitude is not None
            and longitude is not None
            and i < len(dni_forecast)
            and i < len(diffuse_forecast)
            and i < len(timestamps_utc)
        ):
            dt_mid = timestamps_utc[i].replace(minute=30, second=0, microsecond=0)
            elevation, azimuth = _solar_position(dt_mid, latitude, longitude)
            for side, area in areas.items():
                poa = _poa_irradiance(
                    ghi,
                    dni_forecast[i],
                    diffuse_forecast[i],
                    elevation,
                    azimuth,
                    90.0,
                    WINDOW_AZIMUTH_DEG.get(side, 180.0),
                    albedo=ground_albedo,
                )
                gain_w += area * poa * shgc
        else:
            for side, area in areas.items():
                gain_w += area * ghi * fallback_factor.get(side, 0.6) * shgc
        result.append(max(0.0, gain_w / 1000.0))
    return result
