# 频率响应（测试用题库片段，题目与解答为自拟示例）

## 知识点3：放大器的频率响应

**`CH10-KP3-01`**: 共射放大电路，$R_s$ = 1 kΩ，$r_{bb'}$ = 0.2 kΩ，β = 100，$C_\mu$ = 0.5 pF，$C_\pi$ = 14.8 pF，$R_L$ = 5 kΩ，$I_{CQ}$ = 1 mA，$V_T$ = 26 mV。用米勒定理画出等效电路并求上限截止频率 $f_H$。

[IMG:https://example.org/kp3-01-circuit.png]

> (1) 小信号参数
>
[IMG:https://example.org/image-20221006192801544.png]

>
> $g_m = I_{CQ}/V_T = 1/26\ \Omega^{-1}$
>
> $r_{b'e} = \beta / g_m = 2600\Omega$
>
> $C'_\pi = C_\pi + (1 + g_m R_L) C_\mu = 111.5{\rm pF}$
>
> (2) 上限频率
>
> $\omega_H = 1/(R C'_\pi) = 10.94 \times 10^6 {\rm rad/s}$
>
> $f_H = \omega_H / 2\pi = 1.74{\rm MHz}$

**`CH10-KP3-02`**: 高频段增益下降的主要原因是 ________ 。

A. 耦合电容　B. 晶体管极间电容

> B

**`CH10-KP3-09`**: 三极管放大电路，所有电容 10 μF，$V_{CC}$ = 10 V，β = 200，估算高频截止频率。

[IMG:https://example.org/kp3-09-circuit.png]

> $C_{in} = C_\pi + (1 + A_v) C_\mu = 1.44{\rm nF}$
>
> $f_H = 387{\rm kHz}$

## 知识点4：其他
