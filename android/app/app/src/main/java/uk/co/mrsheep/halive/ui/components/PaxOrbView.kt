package uk.co.mrsheep.halive.ui.components

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RadialGradient
import android.graphics.RectF
import android.graphics.Shader
import android.util.AttributeSet
import android.view.View
import android.view.animation.LinearInterpolator
import kotlin.math.min
import kotlin.math.sin

/**
 * Pax v3 Animated 3-State Orb Visualizer.
 *
 * Supports three explicit states:
 * - DORMANT: calm standby ring with minimal CPU usage.
 * - ACTIVE: audio-reactive multi-ring glow for listening/speaking.
 * - EXECUTING: rotating orbital arc and amber-teal pulse during tool/skill execution.
 */
class PaxOrbView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0
) : View(context, attrs, defStyleAttr) {

    enum class VisualState {
        DORMANT,
        ACTIVE,
        EXECUTING
    }

    private var visualState: VisualState = VisualState.DORMANT
    private var audioLevel: Float = 0f
    private var smoothedLevel: Float = 0f
    private var phase: Float = 0f

    private val corePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.FILL
    }
    private val ringPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
    }
    private val arcPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
    }
    private val arcBounds = RectF()

    private var animator: ValueAnimator? = null

    init {
        contentDescription = "Pax voice orb: standby"
        importantForAccessibility = IMPORTANT_FOR_ACCESSIBILITY_YES
    }

    fun setState(state: VisualState) {
        if (visualState == state) return
        visualState = state
        contentDescription = when (state) {
            VisualState.DORMANT -> "Pax voice orb: standby"
            VisualState.ACTIVE -> "Pax voice orb: active listening and speaking"
            VisualState.EXECUTING -> "Pax voice orb: executing tool or skill"
        }
        updateAnimatorState()
        invalidate()
    }

    fun getState(): VisualState = visualState

    fun setAudioLevel(level: Float) {
        audioLevel = level.coerceIn(0f, 1f)
        if (visualState == VisualState.ACTIVE) {
            invalidate()
        }
    }

    private fun updateAnimatorState() {
        if (!isAttachedToWindow) {
            stopAnimator()
            return
        }
        if (visualState == VisualState.DORMANT) {
            stopAnimator()
        } else {
            startAnimator()
        }
    }

    private fun startAnimator() {
        if (animator?.isRunning == true) return
        animator = ValueAnimator.ofFloat(0f, 360f).apply {
            duration = 2400L
            repeatCount = ValueAnimator.INFINITE
            interpolator = LinearInterpolator()
            addUpdateListener { anim ->
                phase = anim.animatedValue as Float
                smoothedLevel += (audioLevel - smoothedLevel) * 0.25f
                invalidate()
            }
            start()
        }
    }

    private fun stopAnimator() {
        animator?.cancel()
        animator = null
        smoothedLevel = 0f
    }

    override fun onAttachedToWindow() {
        super.onAttachedToWindow()
        updateAnimatorState()
    }

    override fun onDetachedFromWindow() {
        stopAnimator()
        super.onDetachedFromWindow()
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val cx = width / 2f
        val cy = height / 2f
        val maxRadius = min(cx, cy) - paddingLeft.coerceAtLeast(4)
        if (maxRadius <= 4f) return

        val pulse = (sin(Math.toRadians(phase.toDouble())).toFloat() + 1f) * 0.5f

        when (visualState) {
            VisualState.DORMANT -> {
                val baseRadius = maxRadius * 0.58f
                corePaint.shader = RadialGradient(
                    cx, cy, baseRadius,
                    Color.parseColor("#334155"),
                    Color.parseColor("#1E293B"),
                    Shader.TileMode.CLAMP
                )
                canvas.drawCircle(cx, cy, baseRadius, corePaint)

                ringPaint.color = Color.parseColor("#662DD4BF")
                ringPaint.strokeWidth = maxRadius * 0.08f
                canvas.drawCircle(cx, cy, baseRadius * 1.18f, ringPaint)
            }

            VisualState.ACTIVE -> {
                val dynamicBoost = (smoothedLevel * 0.28f) + (pulse * 0.08f)
                val coreRadius = maxRadius * (0.56f + dynamicBoost * 0.55f).coerceAtMost(0.82f)
                val haloRadius = maxRadius * (0.76f + dynamicBoost).coerceAtMost(0.98f)

                // Outer audio-reactive halo
                ringPaint.color = Color.argb((75 + (smoothedLevel * 120).toInt()).coerceIn(60, 210), 45, 212, 191)
                ringPaint.strokeWidth = maxRadius * 0.09f
                canvas.drawCircle(cx, cy, haloRadius, ringPaint)

                // Luminous teal-cyan core
                corePaint.shader = RadialGradient(
                    cx, cy, coreRadius,
                    Color.parseColor("#5EEAD4"),
                    Color.parseColor("#0D9488"),
                    Shader.TileMode.CLAMP
                )
                canvas.drawCircle(cx, cy, coreRadius, corePaint)
            }

            VisualState.EXECUTING -> {
                val coreRadius = maxRadius * (0.52f + pulse * 0.08f)
                corePaint.shader = RadialGradient(
                    cx, cy, coreRadius,
                    Color.parseColor("#FBBF24"),
                    Color.parseColor("#D97706"),
                    Shader.TileMode.CLAMP
                )
                canvas.drawCircle(cx, cy, coreRadius, corePaint)

                val orbitRadius = maxRadius * 0.84f
                arcBounds.set(cx - orbitRadius, cy - orbitRadius, cx + orbitRadius, cy + orbitRadius)
                arcPaint.color = Color.parseColor("#2DD4BF")
                arcPaint.strokeWidth = maxRadius * 0.11f
                canvas.drawArc(arcBounds, phase, 110f, false, arcPaint)

                arcPaint.color = Color.parseColor("#F59E0B")
                canvas.drawArc(arcBounds, phase + 180f, 95f, false, arcPaint)
            }
        }
    }
}
